"""WorkFlowy MCP server implementation using FastMCP."""

import sys
import os
from datetime import datetime
# Also log to file to debug deployment/environment
try:
    startup_base = os.environ.get("LOCALAPPDATA") or os.environ.get("APPDATA")
    if startup_base:
        startup_log_dir = os.path.join(startup_base, "workflowy-mcp", "logs")
        os.makedirs(startup_log_dir, exist_ok=True)
        startup_log_path = os.path.join(startup_log_dir, "reconcile_debug.log")
        with open(startup_log_path, "a", encoding="utf-8") as f:
            f.write(f"[{datetime.now().isoformat()}] DEBUG: Workflowy MCP Server loaded from {__file__}\n")
except Exception:
    pass
print("DEBUG: Workflowy MCP Server loaded from " + __file__, file=sys.stderr)

import asyncio
import json
import logging
import os
import re
import time
from contextlib import asynccontextmanager
from datetime import datetime
from typing import Literal, Any, Awaitable, Callable

from fastmcp import FastMCP

from .client import AdaptiveRateLimiter, WorkFlowyClient
from .config import (
    get_cartographer_file_refresh_dir,
    get_cartographer_jobs_dir,
    is_carto_job_terminal,
    CARTO_GC_ELIGIBLE_STATUSES,
    merge_write_carto_job_status,
    get_nexus_runs_base_dir,
    get_runtime_subdir,
    get_server_config,
    get_server_config_meta,
    get_windsurf_exe_candidates,
    setup_logging,
)
from .models import (
    NodeCreateRequest,
    NodeListRequest,
    NodeUpdateRequest,
    WorkFlowyNode,
)
from .f8_slice_policy import (
    DEFAULT_AUTO_EXPAND_POSTFIX,
    DEFAULT_DEPRECATED_POSTFIX,
    DEFAULT_SUPPRESS_POSTFIX,
    DEFAULT_LOCAL_ANCHOR_POSTFIX,
    SERVER_SIDE_GLIMPSE_EXCLUDE_COMPLETED,
    classify_anchor_tags,
    compile_slice_search_expression,
    collect_deprecated_variant_tags,
    validate_subtree_against_cache,
    diagnose_subtree_edges,
    build_expansion_plan,
    build_slice_subtree_from_cache,
    build_selected_subtree_from_cache,
    build_selected_subtree_from_forest,
    gather_tags_in_forest,
    build_tag_predicate,
    build_anchor_boundary_predicate,
    match_anchor_tag,
    compute_lca_from_cache,
    is_descendant_of_any_root,
    node_has_suppress_ancestor,
    gather_tags_in_subtree,
    render_tags_outline,
    project_slice_final_subtree,
    SliceProjectionInvariantError,
    node_is_curated_for_prefixes,
    normalize_slice_group_tags,
    parse_search_string_to_base_prefixes,
)
from .lightning_rod_search import (
    build_search_predicate,
    LightningRodQueryError,
)
from .cache_render_spec import RenderProjectionSpec, _canonicalize_focus
from .glimpse_since_policy import (
    SINCE_UNIT_SECONDS as _SINCE_UNIT_SECONDS,
    parse_since_window as _parse_since_window,
    classify_since_token as _classify_since_token,
    apply_since_to_forest as _apply_since_to_forest,
    compute_since_window_pivot as _since_compute_window_pivot,
    prune_tree_since as _since_prune_tree_since,
    compute_curated_high_water_mark as _since_compute_curated_high_water_mark,
    collect_leaf_branches as _collect_leaf_branches,
)

class _ClientLogger:
    """Lightweight logger that delegates to _log / log_event.

    Used in place of logging.getLogger(...) so existing logger.info /
    logger.warning / logger.error calls feed into the DAGGER logger
    instead of Python's logging module.
    """

    def __init__(self, component: str = "SERVER") -> None:
        self._component = component

    def _msg(self, msg: object) -> str:
        try:
            return str(msg)
        except Exception:
            return repr(msg)

    def info(self, msg: object, *args: object, **kwargs: object) -> None:
        _log(self._msg(msg), self._component)

    def warning(self, msg: object, *args: object, **kwargs: object) -> None:
        _log(f"WARNING: {self._msg(msg)}", self._component)

    def error(self, msg: object, *args: object, **kwargs: object) -> None:
        _log(f"ERROR: {self._msg(msg)}", self._component)

    def debug(self, msg: object, *args: object, **kwargs: object) -> None:
        _log(f"DEBUG: {self._msg(msg)}", self._component)

    # @beacon[
    #   id=auto-beacon@_ClientLogger.exception-ip3q,
    #   role=_ClientLogger.exception,
    #   slice_labels=core-v1-keep,
    #   kind=ast,
    # ]
    def exception(self, msg: object, *args: object, **kwargs: object) -> None:
        _log(f"EXCEPTION: {self._msg(msg)}", self._component)


logger = _ClientLogger("SERVER")

# Global client instance
_client: WorkFlowyClient | None = None
_rate_limiter: AdaptiveRateLimiter | None = None

# @beacon[
#   id=ws@request-id-demux,
#   slice_labels=ra-websocket,nexus--broker,nexus--glimpse-extension,core-v1-keep,
#   kind=ast,
#   comment=Local MCP-server request_id demultiplexer for the single server<->broker WebSocket. The BROKER already routes correlated replies to the correct MCP server process; this object performs the SECOND demux layer INSIDE that process: _ws_request_response registers request_id->Future before sending, and websocket_handler.put(...) resolves the exact Future instead of dropping frames through a shared FIFO. Non-correlated / unmatched frames still fall through to the legacy queue for existing consumers. This is what makes nested/concurrent Direction-A calls safe (server->tab command triggers tab->server handler triggers server->tab config read, etc.) without waiters cannibalizing each other's replies.
# ]
class _WsRequestIdDemux:
    """Route correlated WS reply frames to per-request Futures.

    The broker's request_id map routes a reply to the correct MCP server socket.
    This local demux routes that reply to the correct coroutine INSIDE this MCP
    server process. Frames with no registered waiter fall through to a legacy
    FIFO so older / non-correlated consumers keep their behavior.
    """

    def __init__(self) -> None:
        self._fallback_queue: asyncio.Queue = asyncio.Queue()
        self._pending: dict[str, asyncio.Future] = {}

    def register_correlated_waiter(self, request_id: str) -> None:
        rid = str(request_id or "")
        if not rid:
            raise ValueError("request_id is required")
        if rid in self._pending:
            raise RuntimeError(f"duplicate request_id waiter: {rid}")
        loop = asyncio.get_running_loop()
        self._pending[rid] = loop.create_future()

    async def wait_for_correlated(self, request_id: str, timeout_s: float) -> dict[str, Any]:
        rid = str(request_id or "")
        fut = self._pending.get(rid)
        if fut is None:
            raise RuntimeError(f"no registered request_id waiter: {rid}")
        try:
            result = await asyncio.wait_for(fut, timeout=float(timeout_s))
            return result if isinstance(result, dict) else {"raw": result}
        finally:
            self.unregister_correlated_waiter(rid)

    def unregister_correlated_waiter(self, request_id: str) -> None:
        rid = str(request_id or "")
        fut = self._pending.pop(rid, None)
        if fut is not None and not fut.done():
            fut.cancel()

    async def put(self, item: Any) -> None:
        rid = item.get("request_id") if isinstance(item, dict) else None
        if rid is not None:
            fut = self._pending.get(str(rid))
            if fut is not None:
                if not fut.done():
                    fut.set_result(item)
                return
        await self._fallback_queue.put(item)

    async def get(self) -> Any:
        """Legacy FIFO fallback for non-correlated / unmatched frames."""
        return await self._fallback_queue.get()


# Global WebSocket connection for DOM cache
_ws_connection = None
_ws_server_task = None
_ws_message_queue = None  # _WsRequestIdDemux for message routing

# Effective max frame size on the broker WebSocket (set in connect_to_broker
# from WORKFLOWY_WS_MAX_SIZE_BYTES env var; default 16 MiB). Exposed at module
# scope so the workflowy_glimpse client side can quote it in error messages
# when a PayloadTooBig close is detected.
_ws_max_size_bytes: int = 16 * 1024 * 1024

# Sidechannel populated by websocket_handler when a connection closes for a
# distinctive, actionable reason (currently: PayloadTooBig). Consumed by
# workflowy_glimpse on receive-timeout so the agent sees an actionable error
# instead of an opaque 30s timeout. Format:
#   {"code": "payload_too_big", "detail": str, "max_size_bytes": int, "at_monotonic": float}
_last_ws_close_reason: dict | None = None

# In-memory job registry for long-running operations (ETCH, NEXUS, etc.)
# @beacon[
#   id=server@_jobs-registry,
#   role=in-memory job registry for ETCH/NEXUS/CARTO async jobs,
#   slice_labels=f9-f12-handlers,ra-carto-jobs,ra-logging,nexus--glimpse-extension,
#   kind=span,
#   show_span=true,
#   comment=Module-level dict tracking in-memory asyncio jobs (ETCH, NEXUS, CARTO_BULK_APPLY). Populated by _start_background_job, scanned by mcp_job_status. RELEVANT TO F12+3 TIMEOUT INVESTIGATION: when 'MCP died' is observed, one diagnostic question is whether the foreground asyncio task representing _run_carto_bulk_visible_apply_job is still alive in this dict but stuck awaiting a downstream call — inspect via mcp_job_status. Detached CARTO_REFRESH workers do NOT live here; they're tracked via JSON files under cartographer_jobs/.,
# ]
_jobs: dict[str, dict[str, Any]] = {}
# @beacon-close[
#   id=server@_jobs-registry,
# ]
_job_counter: int = 0
_job_lock: asyncio.Lock = asyncio.Lock()

# Async /nodes-export cache refresh coordinator
_nodes_export_refresh_task: asyncio.Task | None = None
_nodes_export_refresh_lock: asyncio.Lock = asyncio.Lock()
_nodes_export_refresh_idle_event: asyncio.Event = asyncio.Event()
_nodes_export_refresh_state: str = "idle"
_nodes_export_refresh_rerun_requested: bool = False
_nodes_export_refresh_pending_reasons: list[str] = []
_nodes_export_refresh_idle_event.set()

# Detached CARTO job watcher / quiescence tracking.
# IMPORTANT: this does NOT serialize detached CARTO jobs. Multiple async F12
# folder/file jobs may run in parallel. The watcher only aggregates their
# terminal completion so the server can request exactly one final async
# /nodes-export cache refresh after the active detached set drains.
_carto_jobs_watch_task: asyncio.Task | None = None
_carto_jobs_lock: asyncio.Lock = asyncio.Lock()
_carto_jobs_tracker_initialized: bool = False
_carto_job_states: dict[str, str] = {}
_carto_active_cache_jobs: set[str] = set()
_carto_pending_terminal_cache_jobs: set[str] = set()
_carto_jobs_quiescent_event: asyncio.Event = asyncio.Event()
_carto_jobs_quiescent_event.set()

# AI Dagger root (top-level for MCP workflows)
DAGGER_ROOT_ID = "b49affa1-3930-95e3-b2fe-ad9b881285e2"


# @beacon[
#   id=auto-beacon@get_client-ctk1,
#   role=get_client,
#   slice_labels=core-v1-keep,
#   kind=ast,
# ]
def get_client() -> WorkFlowyClient:
    """Get the global WorkFlowy client instance."""
    global _client
    if _client is None:
        raise RuntimeError("WorkFlowy client not initialized. Server not started properly.")
    return _client


# SERVER BOUNDARY PLAN:
# This file is the public MCP surface and server orchestration layer. It mixes
# installable core tooling with advanced NEXUS/lab wrappers and some Dan-specific
# compatibility behavior that should not survive unchanged in a clean Core v1.
# @beacon[
#   id=svcv1@file-boundary,
#   role=boundary split: server.py public mcp surface mixed core-v1 vs lab-only wrappers,
#   slice_labels=nexus-portability,nexus-split-boundary,
#   kind=span,
#   show_span=false,
# ]
# CORE V1 KEEPER:
# WebSocket lifecycle, UUID navigation, F9/F10/F12 handler routing, detached
# CARTO job orchestration, and MCP job status/cancel handling form a core
# installable surface for shared human-agent interaction.
# @beacon[
#   id=svcv1@websocket-f12-infra,
#   role=core keeper: websocket lifecycle plus f9-f12 and carto job orchestration,
#   slice_labels=nexus-portability,nexus-core-v1,
#   kind=span,
#   show_span=false,
# ]
# @beacon[
#   id=auto-beacon@get_ws_connection-bjsi,
#   role=ƒ get_ws_connection(),
#   slice_labels=f9-f12-handlers,ra-carto-jobs,ra-websocket,nexus--glimpse-extension,core-v1-keep,
#   kind=ast,
# ]
def get_ws_connection():
    """Get the current WebSocket connection and message queue (if any)."""
    global _ws_connection, _ws_message_queue
    return _ws_connection, _ws_message_queue


# @beacon[
#   id=svcv1@ws-close-reason,
#   role=accessor for last distinctive WebSocket close reason (PayloadTooBig etc),
#   slice_labels=ra-websocket,nexus--glimpse-extension,core-v1-keep,
#   kind=ast,
# ]
def get_and_clear_ws_close_reason(since_monotonic: float | None = None) -> dict | None:
    """Return the last distinctive WebSocket close reason and clear it.

    Used by ``workflowy_glimpse`` on receive-timeout to surface actionable
    errors (e.g. PayloadTooBig from oversized GLIMPSE responses) instead of
    an opaque ``asyncio.TimeoutError``. The ``since_monotonic`` filter, when
    provided, returns the reason only if it was recorded at or after that
    moment; this prevents a stale close reason from a previous request from
    contaminating the current request's error path.
    """
    global _last_ws_close_reason
    reason = _last_ws_close_reason
    if reason is None:
        return None
    if since_monotonic is not None and reason.get("at_monotonic", 0.0) < since_monotonic:
        return None
    _last_ws_close_reason = None
    return reason


# @beacon[
#   id=auto-beacon@get_ws_connection_with_grace_wait,
#   role=async grace-wait helper that polls for a live WebSocket peer,
#   slice_labels=ra-websocket,nexus--glimpse-extension,core-v1-keep,
#   kind=ast,
#   comment=Belt-and-suspenders against MV3 SW idle race. If GLIMPSE arrives while the Chrome service worker is between idle-death and chrome.alarms rescue (~30s cycle), wait up to ~6s for the SW to reconnect rather than fail immediately. Reduces user-perceived dead-window from ~30s worst-case to ~0s.,
# ]
async def get_ws_connection_with_grace_wait(
    max_wait_seconds: float = 6.0,
    poll_interval_seconds: float = 0.25,
):
    """Return (ws_conn, ws_queue), waiting up to ``max_wait_seconds`` for a
    live WebSocket peer to (re)connect if none is currently available.

    Background
    ----------
    The Chrome extension service worker that owns the browser-side WebSocket
    can be killed by Chrome's MV3 idle timeout (~30s of no activity). We
    register a chrome.alarms keepalive that wakes the SW every 30s and
    reconnects the WebSocket, but there is a residual race window of ~0-30s
    between SW death and the next alarm fire where the Python server has no
    peer connected. Without grace, a GLIMPSE call arriving in that window
    fails immediately with ``WebSocket unavailable``.

    This helper polls ``get_ws_connection()`` every ``poll_interval_seconds``
    for up to ``max_wait_seconds``. Default 6s is comfortably longer than
    the worst-case alarm-fire-plus-reconnect latency we have observed (~1-2s
    from SW wake to ``_ws_connection`` being repopulated by the
    ``websocket_handler``), giving us a high-confidence rescue path.

    Returns the same ``(ws_conn, ws_queue)`` tuple as ``get_ws_connection()``.
    The caller should still handle the case where both are ``None`` (i.e.,
    no peer came back inside the grace window).
    """
    import asyncio as _asyncio

    ws_conn, ws_queue = get_ws_connection()
    if ws_conn is not None and ws_queue is not None:
        return ws_conn, ws_queue

    log_event(
        f"GLIMPSE: no live WebSocket peer; waiting up to {max_wait_seconds:.1f}s "
        f"for SW alarm-rescued reconnect (poll {poll_interval_seconds:.2f}s)",
        "WS_GRACE",
    )
    deadline = _asyncio.get_event_loop().time() + max_wait_seconds
    while _asyncio.get_event_loop().time() < deadline:
        await _asyncio.sleep(poll_interval_seconds)
        ws_conn, ws_queue = get_ws_connection()
        if ws_conn is not None and ws_queue is not None:
            log_event(
                "GLIMPSE: WebSocket peer reconnected inside grace window; proceeding",
                "WS_GRACE",
            )
            return ws_conn, ws_queue

    log_event(
        f"GLIMPSE: WebSocket peer did NOT reconnect within {max_wait_seconds:.1f}s grace window; returning None",
        "WS_GRACE",
    )
    return None, None


# @beacon[
#   id=cache-refresh@async-coordinator,
#   role=async nodes-export cache refresh coordinator,
#   slice_labels=ra-workflowy-cache,f9-f12-handlers,ra-websocket,
#   kind=span,
#   show_span=false,
# ]
# @beacon[
#   id=cache-refresh@_send_ws_json_best_effort,
#   role=⚡ _send_ws_json_best_effort(payload),
#   slice_labels=ra-workflowy-cache,f9-f12-handlers,ra-websocket,core-v1-keep,
#   kind=ast,
# ]
async def _send_ws_json_best_effort(payload: dict[str, Any]) -> bool:
    """Best-effort WebSocket send for server-originated status updates.

    MV3 SW-idle-kill race (fix, June 2026)
    --------------------------------------
    Server-originated status pushes (cache-refresh 'running' / terminal
    'result' events, etc.) are emitted at arbitrary times relative to the
    Chrome service worker's lifecycle. A long operation — e.g. a /nodes-export
    cache refresh that waits out the ~1-per-minute rate limit and then takes a
    few seconds — can straddle an MV3 idle-kill of the service worker that owns
    the browser-side WebSocket. When that happens, the connection captured by a
    plain ``get_ws_connection()`` at send-time is ``None`` or stale, and the
    payload is silently dropped. This is exactly the symptom Dan reported: the
    'running' status arrives (sent immediately, same turn as the button click,
    on the live socket) but the terminal 'result' never does (sent seconds
    later, after the SW has cycled).

    Fix: resolve the connection through ``get_ws_connection_with_grace_wait``,
    which polls briefly for the chrome.alarms-rescued reconnect rather than
    giving up instantly. This is the same belt-and-suspenders path GLIMPSE
    already uses. Kept best-effort: if no peer returns inside the grace
    window, we still fail quietly (return False) rather than raise.
    """
    ws_conn, _ = await get_ws_connection_with_grace_wait()
    if ws_conn is None:
        log_event(
            f"Dropping WebSocket payload action={payload.get('action')}: "
            f"no live peer within grace window",
            "CACHE_SYNC",
        )
        return False
    try:
        await ws_conn.send(json.dumps(payload))
        return True
    except Exception as e:  # noqa: BLE001
        log_event(
            f"Failed to send WebSocket payload action={payload.get('action')}: {e}",
            "CACHE_SYNC",
        )
        return False


# ---------------------------------------------------------------------------
# Cache-refresh skip toggle (Dan, May 2026)
#
# When enabled (via the widget's "Skip refresh" toggle), the orchestrator-side
# pre-flight quiescence AND post-op cache refreshes are bypassed entirely for
# the duration of the timer. The detached workers themselves are NOT modified;
# they still write `cache_refresh_required=true` to their job JSON files. The
# server-side `_refresh_carto_job_tracker_once` and `_request_nodes_export_
# cache_refresh_async` simply no-op while the toggle is active, so completed
# workers' refresh requests are dropped on the floor by design.
#
# MULTI-SERVER STATE (June 2026): the skip toggle must be GLOBAL across every
# MCP server, because under the GLIMPSE broker the server that receives the
# toggle click and the server that later runs the F12 work may differ (the
# broker routes browser-initiated frames to a single PRIMARY worker, and the
# primary can be promoted/changed on disconnect). A per-process module-level
# flag therefore leaked: the toggle was set on one process while another did
# the refresh, so the skip silently had no effect (Glitch 1, found in live
# multi-server testing).
#
# Fix: persist the skip-until deadline to a tiny SHARED FILE in the runtime
# base dir, using WALL-CLOCK epoch seconds (time.time()) rather than
# time.monotonic() — monotonic clocks are only comparable WITHIN one process
# and cannot be shared across processes. Any server reads the same truth.
# Absent/empty/<=now means the toggle is OFF. On a fresh machine with no file,
# the safe default (OFF) is preserved. A clock change could at most mis-time a
# <=1h bounded toggle slightly — negligible versus the cross-process win.
# ---------------------------------------------------------------------------
_CACHE_REFRESH_SKIP_FILENAME = "cache_refresh_skip_until"


# @beacon[
#   id=cache-refresh@_cache_refresh_skip_file,
#   slice_labels=ra-workflowy-cache,f9-f12-handlers,ra-websocket,nexus--broker,
#   kind=ast,
#   comment=Path to the shared cross-process cache-refresh skip-toggle state file (wall-clock epoch deadline) in the runtime base dir. Shared by all MCP servers so the toggle is global under multi-server broker routing.,
# ]
def _cache_refresh_skip_file() -> "Path":
    """Return the path to the shared skip-toggle deadline file."""
    from pathlib import Path
    return Path(get_runtime_subdir()) / _CACHE_REFRESH_SKIP_FILENAME


# @beacon[
#   id=cache-refresh@_cache_refresh_skip_until_epoch,
#   slice_labels=ra-workflowy-cache,f9-f12-handlers,ra-websocket,nexus--broker,
#   kind=ast,
#   comment=Read the shared skip-toggle wall-clock epoch deadline from disk (0.0 if absent/empty/unreadable). Best-effort; fail-open to 0.0 (toggle OFF).,
# ]
def _cache_refresh_skip_until_epoch() -> float:
    """Read the shared skip-until wall-clock deadline (epoch seconds).

    Returns 0.0 when the file is absent, empty, or unreadable (fail-open to
    'toggle OFF'). Cross-process: every MCP server reads the same file.
    """
    try:
        path = _cache_refresh_skip_file()
        if not path.exists():
            return 0.0
        raw = path.read_text(encoding="utf-8").strip()
        if not raw:
            return 0.0
        return float(raw)
    except Exception:  # noqa: BLE001 - best-effort; never break the caller
        return 0.0


# @beacon[
#   id=cache-refresh@_cache_refresh_should_skip,
#   slice_labels=ra-workflowy-cache,f9-f12-handlers,ra-websocket,nexus--broker,
#   kind=ast,
#   comment=Return True iff the user-controlled cache-refresh skip toggle is currently active. Reads the SHARED on-disk wall-clock deadline so the toggle is honored regardless of which MCP server (primary) does the work. Best-effort cleanup of the file once expired.,
# ]
def _cache_refresh_should_skip() -> bool:
    """Return True iff the cache-refresh skip toggle is currently active.

    Reads the SHARED on-disk wall-clock deadline (see module note above) so
    the toggle is global across all MCP servers under broker routing. Once the
    deadline has passed, best-effort removes the stale file. On a machine with
    no file the default is OFF, the desired safe default.
    """
    until = _cache_refresh_skip_until_epoch()
    if until <= 0.0:
        return False
    if time.time() >= until:
        # Expired: best-effort cleanup so the file doesn't linger.
        try:
            _cache_refresh_skip_file().unlink(missing_ok=True)
        except Exception:  # noqa: BLE001
            pass
        return False
    return True


# @beacon[
#   id=cache-refresh@_cache_refresh_remaining_seconds,
#   slice_labels=ra-workflowy-cache,f9-f12-handlers,ra-websocket,nexus--broker,
#   kind=ast,
#   comment=Seconds remaining on the skip toggle, or 0.0 if inactive/expired. Derived from the SHARED on-disk wall-clock deadline.,
# ]
def _cache_refresh_remaining_seconds() -> float:
    """Return seconds remaining on the skip toggle, or 0.0 if inactive."""
    until = _cache_refresh_skip_until_epoch()
    if until <= 0.0:
        return 0.0
    return max(0.0, until - time.time())


# @beacon[
#   id=cache-refresh@_set_cache_refresh_skip,
#   slice_labels=ra-workflowy-cache,f9-f12-handlers,ra-websocket,nexus--broker,
#   kind=ast,
#   comment=Enable/disable the shared cross-process cache-refresh skip toggle by writing/removing the wall-clock deadline file. Used by the set_cache_refresh_skip WebSocket handler.,
# ]
def _set_cache_refresh_skip(enabled: bool, duration_seconds: float) -> None:
    """Persist the skip-toggle state to the shared on-disk deadline file.

    enabled=True  -> write (time.time() + duration_seconds) as the deadline.
    enabled=False -> remove the file (toggle OFF for all servers).
    Best-effort: errors are swallowed so the handler can still respond.
    """
    path = _cache_refresh_skip_file()
    if enabled:
        deadline = time.time() + duration_seconds
        path.write_text(f"{deadline:.3f}", encoding="utf-8")
    else:
        try:
            path.unlink(missing_ok=True)
        except Exception:  # noqa: BLE001
            pass


# @beacon[
#   id=cache-refresh@_emit_nodes_export_cache_status,
#   role=⚡ _emit_nodes_export_cache_status(status: str),
#   slice_labels=ra-workflowy-cache,f9-f12-handlers,ra-websocket,core-v1-keep,
#   kind=ast,
# ]
async def _emit_nodes_export_cache_status(
    status: str,
    *,
    reason: str | None = None,
    source: str | None = None,
    details: dict[str, Any] | None = None,
) -> None:
    """Emit cache-refresh lifecycle status to the Workflowy widget."""
    payload: dict[str, Any] = {
        "action": "refresh_nodes_export_cache_status",
        "status": status,
    }
    if reason:
        payload["reason"] = reason
    if source:
        payload["source"] = source
    if details:
        payload.update(details)
    await _send_ws_json_best_effort(payload)


# @beacon[
#   id=cache-refresh@_nodes_export_cache_refresh_worker,
#   role=⚡ _nodes_export_cache_refresh_worker(),
#   slice_labels=ra-workflowy-cache,f9-f12-handlers,ra-websocket,core-v1-keep,
#   kind=ast,
# ]
async def _nodes_export_cache_refresh_worker() -> None:
    """Run coalesced /nodes-export cache refreshes in the server process."""
    global _nodes_export_refresh_task
    global _nodes_export_refresh_state
    global _nodes_export_refresh_rerun_requested
    global _nodes_export_refresh_pending_reasons

    try:
        while True:
            async with _nodes_export_refresh_lock:
                reasons = list(_nodes_export_refresh_pending_reasons) or ["unspecified"]
                _nodes_export_refresh_pending_reasons.clear()
                _nodes_export_refresh_rerun_requested = False
                _nodes_export_refresh_state = "running"

            joined_reason = "; ".join(reasons)
            log_event(
                f"Starting /nodes-export cache refresh (reasons={joined_reason})",
                "CACHE_SYNC",
            )
            await _emit_nodes_export_cache_status(
                "running",
                reason=joined_reason,
                source="server",
                details={"coalesced_reasons": reasons, "async_triggered": True},
            )

            try:
                client = get_client()
                result = await client.refresh_nodes_export_cache()
            except Exception as e:  # noqa: BLE001
                log_event(
                    f"/nodes-export cache refresh failed: {e}",
                    "CACHE_SYNC",
                )
                result = {"success": False, "error": str(e)}

            payload: dict[str, Any] = {
                "action": "refresh_nodes_export_cache_result",
                **result,
                "async_triggered": True,
                "coalesced_reasons": reasons,
            }
            await _send_ws_json_best_effort(payload)

            async with _nodes_export_refresh_lock:
                rerun = (
                    _nodes_export_refresh_rerun_requested
                    or bool(_nodes_export_refresh_pending_reasons)
                )
                if rerun:
                    _nodes_export_refresh_state = "queued"
                    _nodes_export_refresh_rerun_requested = False
                else:
                    _nodes_export_refresh_state = "idle"
                    _nodes_export_refresh_task = None
                    _nodes_export_refresh_idle_event.set()

            if rerun:
                log_event(
                    "Re-queueing /nodes-export cache refresh due to coalesced request(s)",
                    "CACHE_SYNC",
                )
                await _emit_nodes_export_cache_status(
                    "queued",
                    reason="coalesced-rerun",
                    source="server",
                    details={"async_triggered": True},
                )
                continue

            break
    except Exception as e:  # noqa: BLE001
        async with _nodes_export_refresh_lock:
            _nodes_export_refresh_state = "idle"
            _nodes_export_refresh_task = None
            _nodes_export_refresh_idle_event.set()
        log_event(
            f"Unhandled cache refresh coordinator failure: {e}",
            "CACHE_SYNC",
        )
        await _send_ws_json_best_effort(
            {
                "action": "refresh_nodes_export_cache_result",
                "success": False,
                "error": str(e),
                "async_triggered": True,
            }
        )


# @beacon[
#   id=cache-refresh@_request_nodes_export_cache_refresh_async,
#   role=⚡ _request_nodes_export_cache_refresh_async(reason: str),
#   slice_labels=ra-workflowy-cache,f9-f12-handlers,ra-websocket,core-v1-keep,
#   kind=ast,
# ]
async def _request_nodes_export_cache_refresh_async(
    reason: str,
    *,
    source: str,
) -> dict[str, Any]:
    """Queue a coalesced async /nodes-export cache refresh.

    SKIP TOGGLE: when the user-controlled cache-refresh skip toggle is active,
    this function returns immediately with a sentinel result and does NOT
    queue a refresh. This is the single choke point that bypasses BOTH the
    sync post-op refreshes (called directly by handlers) AND the async
    completion-driven refresh (called by `_refresh_carto_job_tracker_once`
    when detached CARTO workers drain), so the detached workers themselves
    do not need to know about the toggle at all (Option A architecture).
    """
    global _nodes_export_refresh_task
    global _nodes_export_refresh_state
    global _nodes_export_refresh_rerun_requested
    global _nodes_export_refresh_pending_reasons

    clean_reason = (reason or source or "unspecified").strip()

    if _cache_refresh_should_skip():
        remaining = _cache_refresh_remaining_seconds()
        log_event(
            f"\U0001F6AB Skipping /nodes-export cache refresh (toggle ON, ~{remaining:.0f}s remaining; "
            f"reason={clean_reason}, source={source})",
            "CACHE_SYNC",
        )
        skipped_result = {
            "success": True,
            "scheduled": False,
            "skipped": True,
            "skip_reason": "cache_refresh_skip_toggle_active",
            "skip_remaining_seconds": remaining,
            "state": _nodes_export_refresh_state,
            "reason": clean_reason,
            "source": source,
        }
        # Important UI contract: a manual or post-flight cache-refresh request
        # made while the skip toggle is active must still produce a terminal
        # result event. Otherwise the Electron widget can remain stuck on a
        # previous "Refreshing /nodes-export cache..." status indefinitely.
        await _send_ws_json_best_effort(
            {
                "action": "refresh_nodes_export_cache_result",
                **skipped_result,
                "async_triggered": True,
            }
        )
        return skipped_result

    async with _nodes_export_refresh_lock:
        if clean_reason and clean_reason not in _nodes_export_refresh_pending_reasons:
            _nodes_export_refresh_pending_reasons.append(clean_reason)

        active = (
            _nodes_export_refresh_task is not None
            and not _nodes_export_refresh_task.done()
        )
        if active:
            _nodes_export_refresh_rerun_requested = True
            log_event(
                f"Queued coalesced /nodes-export cache refresh (reason={clean_reason}, source={source})",
                "CACHE_SYNC",
            )
            return {
                "success": True,
                "scheduled": False,
                "coalesced": True,
                "state": _nodes_export_refresh_state,
                "reason": clean_reason,
                "source": source,
            }

        _nodes_export_refresh_state = "queued"
        _nodes_export_refresh_idle_event.clear()
        _nodes_export_refresh_task = asyncio.create_task(_nodes_export_cache_refresh_worker())

    log_event(
        f"Scheduled /nodes-export cache refresh (reason={clean_reason}, source={source})",
        "CACHE_SYNC",
    )
    await _emit_nodes_export_cache_status(
        "queued",
        reason=clean_reason,
        source=source,
        details={"async_triggered": True},
    )
    return {
        "success": True,
        "scheduled": True,
        "coalesced": False,
        "state": "queued",
        "reason": clean_reason,
        "source": source,
    }


# @beacon[
#   id=cache-refresh@_await_nodes_export_cache_quiescent,
#   role=⚡ _await_nodes_export_cache_quiescent(reason: str),
#   slice_labels=ra-workflowy-cache,f9-f12-handlers,core-v1-keep,
#   kind=ast,
# ]
async def _await_nodes_export_cache_quiescent(reason: str) -> None:
    """Wait until any queued/running cache refresh has fully settled."""
    waited = False
    while True:
        async with _nodes_export_refresh_lock:
            active = (
                (_nodes_export_refresh_task is not None and not _nodes_export_refresh_task.done())
                or _nodes_export_refresh_state in {"queued", "running"}
                or _nodes_export_refresh_rerun_requested
                or bool(_nodes_export_refresh_pending_reasons)
            )
            idle_event = _nodes_export_refresh_idle_event

        if not active:
            if waited:
                log_event(
                    f"/nodes-export cache refresh quiescent; continuing ({reason})",
                    "CACHE_SYNC",
                )
            return

        if not waited:
            log_event(
                f"Waiting for /nodes-export cache refresh quiescence before continuing ({reason})",
                "CACHE_SYNC",
            )
            waited = True
        await idle_event.wait()


# @beacon-close[
#   id=cache-refresh@async-coordinator,
# ]
# @beacon[
#   id=cache-refresh@_get_carto_jobs_base_dir,
#   role=ƒ _get_carto_jobs_base_dir(),
#   slice_labels=ra-workflowy-cache,ra-carto-jobs,f9-f12-handlers,nexus--config,nexus-loading-flow,core-v1-keep,
#   kind=ast,
# ]
def _get_carto_jobs_base_dir() -> str:
    """Return the detached CARTO job directory.

    Resolution order:
    1. workflowy_nexus JSON config (`paths.cartographerJobsDir`)
    2. portable per-user runtime state fallback
    """
    return str(get_cartographer_jobs_dir())


# @beacon[
#   id=auto-beacon@_get_carto_file_refresh_dir-6xxu,
#   role=_get_carto_file_refresh_dir,
#   slice_labels=core-v1-keep,
#   kind=ast,
# ]
def _get_carto_file_refresh_dir() -> str:
    """Return the per-file Cartographer refresh artifacts directory."""
    return str(get_cartographer_file_refresh_dir())


# @beacon[
#   id=cache-refresh@_scan_carto_job_files,
#   role=ƒ _scan_carto_job_files(base_dir_str),
#   slice_labels=ra-workflowy-cache,ra-carto-jobs,f9-f12-handlers,core-v1-keep,
#   kind=ast,
# ]
def _scan_carto_job_files(base_dir_str: str | None = None) -> list[dict[str, Any]]:
    """Scan detached CARTO job JSON files for status/progress snapshots.

    The JSON files are the machine-readable contract for detached CARTO jobs.
    Human-readable .log files remain for debugging only and are intentionally
    not parsed by the coordinator.
    """
    from pathlib import Path
    import json as json_module  # type: ignore[redefined-builtin]

    base_dir = Path(base_dir_str or _get_carto_jobs_base_dir())
    results: list[dict[str, Any]] = []
    if not base_dir.exists():
        return results

    for job_path in base_dir.glob("*.json"):
        try:
            with job_path.open("r", encoding="utf-8") as jf:
                job = json_module.load(jf)
        except Exception:
            continue

        job_type = str(job.get("type") or "")
        if not job_type.startswith("CARTO_"):
            continue

        status = job.get("status", "unknown")
        error = job.get("error")
        pid = job.get("pid")
        detached_flag = bool(job.get("detached", True))

        # Server-local CARTO_BULK_APPLY jobs run inside the MCP process rather than
        # as detached workers. If the MCP server restarts mid-job, the JSON may be
        # left behind in queued/running state. Treat such jobs as failed so they do
        # not block quiescence forever.
        if job_type == "CARTO_BULK_APPLY" and str(status).lower() in {"queued", "running", "waiting"}:
            try:
                job_pid = int(pid) if pid is not None else None
            except Exception:
                job_pid = None
            if job_pid is not None and job_pid != os.getpid():
                status = "failed"
                error = error or "Server-local CARTO_BULK_APPLY job orphaned after MCP restart."

        # Forward the structured warnings list + count so the GLIMPSE widget
        # can show the actual warning MESSAGES (e.g. on hover) without a log
        # dive. The job JSON already carries these (written by the pipeline /
        # refresh path and kept sticky+accumulating by merge_write_carto_job_
        # status); _scan_carto_job_files historically dropped them, so the
        # widget only ever saw the count. We now ride them along the existing
        # once-per-second carto_list_jobs poll (no separate query, no log
        # parsing, no job-matching). Defensive: coerce to a list, cap the
        # forwarded entries so a pathological job can't bloat the frame, and
        # derive warning_count from the stored value when present else len().
        raw_warnings = job.get("warnings")
        warnings_list = list(raw_warnings) if isinstance(raw_warnings, list) else []
        _WARNINGS_FRAME_CAP = 200
        if len(warnings_list) > _WARNINGS_FRAME_CAP:
            warnings_list = warnings_list[:_WARNINGS_FRAME_CAP]
        raw_warning_count = job.get("warning_count")
        try:
            warning_count = (
                int(raw_warning_count)
                if raw_warning_count is not None
                else len(warnings_list)
            )
        except Exception:
            warning_count = len(warnings_list)

        jid = job.get("id") or job_path.stem
        results.append(
            {
                "job_id": jid,
                "kind": job_type,
                "status": status,
                "mode": job.get("mode"),
                "root_uuid": job.get("root_uuid"),
                "detached": detached_flag,
                "carto_job_file": str(job_path),
                "log_file": job.get("logs_path"),
                "created_at": job.get("created_at"),
                "updated_at": job.get("updated_at"),
                "progress": job.get("progress"),
                "result_summary": job.get("result_summary"),
                "error": error,
                "pid": pid,
                "cache_refresh_required": job.get("cache_refresh_required"),
                "warnings": warnings_list,
                "warning_count": warning_count,
            }
        )

    return results


# @beacon[
#   id=cache-refresh@_carto_job_requires_cache_refresh,
#   role=ƒ _carto_job_requires_cache_refresh(job),
#   slice_labels=ra-workflowy-cache,ra-carto-jobs,f9-f12-handlers,core-v1-keep,
#   kind=ast,
# ]
def _carto_job_requires_cache_refresh(job: dict[str, Any]) -> bool:
    """Return True when a detached CARTO job should trigger final cache sync."""
    if "cache_refresh_required" in job:
        return bool(job.get("cache_refresh_required"))
    return str(job.get("kind") or job.get("type") or "").upper() == "CARTO_REFRESH"


# @beacon[
#   id=auto-beacon@_delete_carto_job_artifacts,
#   role=delete CARTO job JSON/log/folder artifacts for a terminal job,
#   slice_labels=ra-carto-jobs,core-v1-keep,
#   kind=ast,
#   comment=Shared deletion primitive used by manual job-history clearing. Deletes job JSON, logs_path, and the per-job folder named <YYYYMMDD-HHMMSS>_<job-id> when present. Best-effort and never raises to callers.,
# ]
def _delete_carto_job_artifacts(base_path, job_path, job: dict[str, Any]) -> dict[str, Any]:
    """Best-effort deletion of one CARTO job's JSON/log/folder artifacts."""
    from pathlib import Path

    deleted: list[str] = []
    errors: list[str] = []
    base_path = Path(base_path)
    job_path = Path(job_path)

    def _unlink(path_like) -> None:
        if not path_like:
            return
        try:
            path = Path(str(path_like))
            if path.exists() and path.is_file():
                path.unlink(missing_ok=True)
                deleted.append(str(path))
        except Exception as e:  # noqa: BLE001
            errors.append(f"{path_like}: {e}")

    _unlink(job.get("logs_path"))

    try:
        if job_path.exists() and job_path.is_file():
            job_path.unlink(missing_ok=True)
            deleted.append(str(job_path))
    except Exception as e:  # noqa: BLE001
        errors.append(f"{job_path}: {e}")

    try:
        import shutil
        from datetime import datetime

        jid = job.get("id") or job_path.stem
        job_dir_name = str(jid)
        created_str = job.get("created_at")
        if isinstance(created_str, str) and created_str:
            try:
                ts = datetime.fromisoformat(str(created_str))
                prefix = ts.strftime("%Y%m%d-%H%M%S")
                job_dir_name = f"{prefix}_{jid}"
            except Exception:  # noqa: BLE001
                pass

        job_dir = base_path / job_dir_name
        if job_dir.exists() and job_dir.is_dir():
            shutil.rmtree(job_dir, ignore_errors=True)
            deleted.append(str(job_dir))
    except Exception as e:  # noqa: BLE001
        errors.append(f"job_dir: {e}")

    return {"deleted": deleted, "errors": errors}


# @beacon[
#   id=auto-beacon@_clear_carto_job_history,
#   role=clear terminal CARTO job history including failed/warning jobs,
#   slice_labels=ra-carto-jobs,core-v1-keep,nexus--glimpse-extension,
#   kind=ast,
#   comment=Manual widget-triggered cleanup. Deletes CARTO job JSON/log/folder artifacts for every TERMINAL job (completed / completed_with_warnings / failed / cancelled) while preserving every NON-terminal job. DENY-BY-DEFAULT: it consults config.is_carto_job_terminal() -- the SAME shared predicate _gc_carto_jobs uses -- so a job in ANY in-flight OR unrecognized/blank/future status is preserved (never deleted), which is what protects a >1h first-map run that briefly presents a novel status. ALSO sweeps orphaned per-job terminal-refresh claim files under .refresh_claims/ (<job_id>.claim.json), skipping only claims that belong to a still-non-terminal job — closing the same blind spot the age-based _gc_carto_jobs Phase 3 covers, so a manual 'Clear job history' click does not leave claim files piling up.,
# ]
def _clear_carto_job_history(base_dir_str: str | None = None) -> dict[str, Any]:
    """Delete every TERMINAL CARTO job's artifacts, preserving all others.

    Deletion is DENY-BY-DEFAULT: a job is removed only when
    ``config.is_carto_job_terminal(status)`` is True (an explicitly known
    finished state — completed / completed_with_warnings / failed /
    cancelled). This is the SAME shared predicate ``_gc_carto_jobs`` uses, so
    the two paths can never disagree about "is this job still running?". Any
    job whose status is in-flight (queued / running / waiting / pending /
    cancelling) OR is unrecognized / blank / a future value we have not
    catalogued yet is NON-terminal and therefore PRESERVED. That is the
    critical safety property: a long-running first-map that momentarily
    presents a novel status can never be deleted out from under itself, and a
    new in-flight status added to the worker later shows up in the widget
    (drawing us to catalogue it) rather than silently becoming deletable.

    (Unlike the age-based GC, this manual path intentionally also clears the
    ``failed`` and ``completed_with_warnings`` states — the GC exempts those
    so the user can revisit them; the whole point of the button is to clear
    them on demand once dealt with. Both are terminal, so both are eligible
    here.)

    Also sweeps orphaned per-job terminal-refresh claim files under
    ``.refresh_claims/`` (``<job_id>.claim.json``). Historically this manual
    path shared a blind spot with Phase 1 of ``_gc_carto_jobs``: both scan
    ``base_path.glob("*.json")`` and filter on a ``CARTO_*`` ``type`` field,
    which a claim file (in a subdirectory, with no ``type`` key) never
    matches — so claim files accumulated without bound between the ~hourly GC
    sweeps and were never touched by the widget's "Clear job history" button.
    We now delete every claim file whose owning job is NOT still non-terminal
    (including orphaned claims whose job JSON is already gone), preserving
    only claims for jobs we deliberately keep. A claim's sole purpose
    (deduping the one completion-triggered /nodes-export refresh) is fully
    discharged within seconds of creation, so deleting a terminal/orphaned
    job's claim is unconditionally safe.
    """
    from pathlib import Path
    import json as json_module  # type: ignore[redefined-builtin]

    base_path = Path(base_dir_str or _get_carto_jobs_base_dir())
    result = {
        "success": True,
        "deleted_jobs": 0,
        "deleted_artifacts": 0,
        "skipped_active_jobs": 0,
        "deleted_claims": 0,
        "errors": [],
    }

    if not base_path.exists():
        return result

    # Track the ids of jobs we PRESERVE (still non-terminal) so their claim
    # files are not swept out from under an in-flight terminal refresh below.
    preserved_job_ids: set[str] = set()

    for job_path in base_path.glob("*.json"):
        try:
            with job_path.open("r", encoding="utf-8") as jf:
                job = json_module.load(jf)
        except Exception as e:  # noqa: BLE001
            result["errors"].append(f"{job_path}: unreadable/corrupt ({e})")
            continue

        if not str(job.get("type") or "").startswith("CARTO_"):
            continue

        # DENY-BY-DEFAULT: delete only KNOWN-terminal jobs; preserve every
        # in-flight / unrecognized / blank status (see is_carto_job_terminal).
        if not is_carto_job_terminal(job.get("status")):
            result["skipped_active_jobs"] += 1
            jid = str(job.get("id") or job_path.stem).strip()
            if jid:
                preserved_job_ids.add(jid)
            continue

        deleted_info = _delete_carto_job_artifacts(base_path, job_path, job)
        result["deleted_jobs"] += 1
        result["deleted_artifacts"] += len(deleted_info.get("deleted") or [])
        result["errors"].extend(deleted_info.get("errors") or [])

    # Sweep orphaned terminal-refresh claim files under .refresh_claims/.
    # Mirror the path resolution used by _carto_refresh_claims_dir (a subdir
    # of base_path) WITHOUT creating it, so a manual clear never conjures the
    # directory just to scan it. Delete any <job_id>.claim.json whose job is
    # not currently active; a claim's idempotency purpose is discharged within
    # seconds of creation, so this is safe for every non-active (or orphaned)
    # job.
    try:
        claims_dir = base_path / ".refresh_claims"
        if claims_dir.exists():
            for claim_path in claims_dir.glob("*.claim.json"):
                try:
                    if not claim_path.is_file():
                        continue
                    # Filename is "<job_id>.claim.json"; strip the .claim.json
                    # suffix to recover the owning job id.
                    claim_job_id = claim_path.name[: -len(".claim.json")].strip()
                    if claim_job_id and claim_job_id in preserved_job_ids:
                        continue
                    claim_path.unlink(missing_ok=True)
                    result["deleted_claims"] += 1
                    result["deleted_artifacts"] += 1
                except Exception as e:  # noqa: BLE001
                    result["errors"].append(f"{claim_path}: claim cleanup failed ({e})")
                    continue
    except Exception as e:  # noqa: BLE001
        # Claim-file cleanup must never break the primary job-history clear.
        result["errors"].append(f".refresh_claims sweep failed ({e})")

    return result


# @beacon[
#   id=cache-refresh@_await_carto_jobs_quiescent,
#   role=⚡ _await_carto_jobs_quiescent(reason: str),
#   slice_labels=ra-workflowy-cache,ra-carto-jobs,f9-f12-handlers,core-v1-keep,
#   kind=ast,
# ]
async def _await_carto_jobs_quiescent(reason: str) -> None:
    """Wait until detached CARTO jobs relevant to cache sync have drained."""
    waited = False
    while True:
        async with _carto_jobs_lock:
            active = bool(_carto_active_cache_jobs)
            idle_event = _carto_jobs_quiescent_event

        if not active:
            if waited:
                log_event(
                    f"Detached CARTO jobs quiescent; continuing ({reason})",
                    "CARTO",
                )
            return

        if not waited:
            log_event(
                f"Waiting for detached CARTO jobs to quiesce before continuing ({reason})",
                "CARTO",
            )
            waited = True
        await idle_event.wait()


# @beacon[
#   id=cache-refresh@_carto_refresh_claims_dir,
#   slice_labels=ra-workflowy-cache,ra-carto-jobs,f9-f12-handlers,core-v1-keep,
#   kind=ast,
#   comment=Directory holding per-job 'final nodes-export refresh' claim files (.refresh_claims/ under the CARTO jobs dir). Co-located with the jobs for config/portability. NOTE: claim files are NOT caught by Phase 1 of _gc_carto_jobs (a non-recursive *.json glob + CARTO_ type filter that a subdir claim file with no type key never matches); they are reaped two ways — age-based by _gc_carto_jobs Phase 3 (mtime sweep of .refresh_claims/*.claim.json), and on-demand by _clear_carto_job_history's manual 'Clear job history' sweep (which deletes every claim whose owning job is not currently active). Claims are tiny idempotency markers, not leases.,
# ]
def _carto_refresh_claims_dir() -> str:
    """Return the directory for per-job terminal-refresh claim files.

    Lives as a `.refresh_claims` subdirectory of the CARTO jobs base dir so it
    travels with the rest of the CARTO job artifacts (same config/portable
    resolution, same neighborhood for cleanup).
    """
    import os as _os
    base = _os.path.join(_get_carto_jobs_base_dir(), ".refresh_claims")
    try:
        _os.makedirs(base, exist_ok=True)
    except Exception:  # noqa: BLE001 - best-effort; claim attempts fail-open below
        pass
    return base


# @beacon[
#   id=cache-refresh@_claim_carto_terminal_refresh_jobs,
#   slice_labels=ra-workflowy-cache,ra-carto-jobs,f9-f12-handlers,core-v1-keep,
#   kind=ast,
#   comment=Cross-process idempotency for the completion-triggered /nodes-export refresh. For each terminal CARTO job id, atomically create <job_id>.claim.json (O_CREAT|O_EXCL); the winner returns it as 'claimed' and owns the single refresh request. Losers (another MCP server already claimed) get nothing back and skip — eliminating the duplicate compounding rate-limited refreshes across N servers. NO lease/timeout by design: the only vulnerable window is the few ms between claim and scheduling the refresh, and the sole consequence of a crash there is a stale cache (dangerous paths force-refresh fail-closed). Never raises.,
# ]
def _claim_carto_terminal_refresh_jobs(job_ids: list[str]) -> list[str]:
    """Atomically claim the final-refresh responsibility for terminal CARTO jobs.

    For each job id, attempt to create a per-job claim file exclusively
    (``O_CREAT | O_EXCL``). Returns the subset of ``job_ids`` THIS process newly
    claimed (i.e. it created the file). Job ids whose claim file already exists
    were claimed by another MCP server and are NOT returned, so only one server
    issues the rate-limited /nodes-export refresh for a given terminal job.

    Idempotency key is ``(job_id, terminal-refresh)`` — NOT wall-clock recency —
    so this never uses "a refresh happened recently" as a correctness substitute.
    Best-effort: any filesystem error on a given id fails OPEN (treat as claimed
    by us) so a transient FS hiccup degrades to the old duplicate-refresh
    behavior rather than silently dropping a needed refresh.
    """
    import os as _os
    import json as _json
    from datetime import datetime as _dt

    claimed: list[str] = []
    claims_dir = _carto_refresh_claims_dir()
    for jid in job_ids:
        safe = str(jid).strip()
        if not safe:
            continue
        claim_path = _os.path.join(claims_dir, f"{safe}.claim.json")
        try:
            # Exclusive create: exactly one process across the machine wins.
            fd = _os.open(claim_path, _os.O_CREAT | _os.O_EXCL | _os.O_WRONLY, 0o600)
            try:
                payload = _json.dumps(
                    {
                        "job_id": safe,
                        "claimed_by_pid": _os.getpid(),
                        "claimed_at": _dt.utcnow().isoformat(),
                    }
                )
                _os.write(fd, payload.encode("utf-8"))
            finally:
                _os.close(fd)
            claimed.append(safe)
        except FileExistsError:
            # Another MCP server already owns this job's final refresh. Skip.
            continue
        except Exception:  # noqa: BLE001
            # FS hiccup: fail OPEN so we don't drop a needed refresh. Worst
            # case is the pre-existing duplicate-refresh behavior for this id.
            claimed.append(safe)
    return claimed


# @beacon[
#   id=cache-refresh@_refresh_carto_job_tracker_once,
#   role=⚡ _refresh_carto_job_tracker_once(),
#   slice_labels=ra-workflowy-cache,ra-carto-jobs,f9-f12-handlers,core-v1-keep,
#   kind=ast,
# ]
async def _refresh_carto_job_tracker_once() -> None:
    """Refresh detached CARTO job state and request one final cache sync.

    Parallel detached CARTO jobs are allowed. We only trigger the final async
    /nodes-export cache refresh after the set of cache-relevant detached jobs
    has drained to zero.
    """
    global _carto_jobs_tracker_initialized
    global _carto_job_states
    global _carto_active_cache_jobs
    global _carto_pending_terminal_cache_jobs

    active_statuses = {"queued", "running"}
    terminal_statuses = {"completed", "failed", "cancelled"}

    jobs = _scan_carto_job_files()
    current_states: dict[str, str] = {}
    current_active: set[str] = set()

    for job in jobs:
        if not _carto_job_requires_cache_refresh(job):
            continue
        jid = str(job.get("job_id") or "").strip()
        if not jid:
            continue
        status = str(job.get("status") or "unknown").lower()
        current_states[jid] = status
        if status in active_statuses:
            current_active.add(jid)

    batch_to_refresh: list[str] = []

    async with _carto_jobs_lock:
        previous_states = dict(_carto_job_states)
        _carto_job_states = current_states
        _carto_active_cache_jobs = current_active

        if current_active:
            _carto_jobs_quiescent_event.clear()
        else:
            _carto_jobs_quiescent_event.set()

        if not _carto_jobs_tracker_initialized:
            _carto_jobs_tracker_initialized = True
            return

        pending = set(_carto_pending_terminal_cache_jobs)

        for jid, status in current_states.items():
            prev = previous_states.get(jid)
            if status in terminal_statuses and (prev is None or prev in active_statuses):
                pending.add(jid)

        for jid, prev in previous_states.items():
            if prev in active_statuses and jid not in current_states:
                pending.add(jid)

        _carto_pending_terminal_cache_jobs = pending

        if not current_active and pending:
            batch_to_refresh = sorted(pending)

    if not batch_to_refresh:
        return

    # Cross-process idempotency: claim the final-refresh responsibility for these
    # terminal jobs so that when MULTIPLE MCP servers each observe the same
    # CARTO job drain, only ONE of them issues the rate-limited /nodes-export
    # refresh. Without this, N servers each fire a refresh for the same
    # completed job, and the ~1/min /nodes-export rate limit (plus exponential
    # backoff) serializes them into multi-minute dead time in the Workflowy GUI.
    # The idempotency key is the job id, never wall-clock recency.
    claimed = _claim_carto_terminal_refresh_jobs(batch_to_refresh)
    if not claimed:
        # Another MCP server already owns the refresh for every job in this
        # batch. Drop our local pending entries (the transition has been
        # handled elsewhere) and do NOT call the rate-limited endpoint.
        async with _carto_jobs_lock:
            for jid in batch_to_refresh:
                _carto_pending_terminal_cache_jobs.discard(jid)
        log_event(
            "Detached CARTO jobs drained, but another MCP server already claimed "
            "the final /nodes-export refresh for: " + ", ".join(batch_to_refresh),
            "CARTO",
        )
        return

    log_event(
        "Detached CARTO jobs drained; requesting final async /nodes-export cache refresh for "
        + ", ".join(claimed),
        "CARTO",
    )

    try:
        request_result = await _request_nodes_export_cache_refresh_async(
            reason="Detached CARTO jobs completed: " + ", ".join(claimed),
            source="carto:detached-drain",
        )
        if not isinstance(request_result, dict) or not request_result.get("success"):
            raise RuntimeError(str(request_result))
    except Exception as e:  # noqa: BLE001
        log_event(
            f"Failed to request completion-triggered cache refresh for detached CARTO jobs: {e}",
            "CARTO",
        )
        return

    # Clear local pending for the WHOLE batch we considered: the jobs we claimed
    # are now being refreshed by us, and any jobs in the batch we did NOT claim
    # are owned by another server, so either way they are no longer ours to
    # track. (claimed is a subset of batch_to_refresh.)
    async with _carto_jobs_lock:
        for jid in batch_to_refresh:
            _carto_pending_terminal_cache_jobs.discard(jid)


# @beacon[
#   id=cache-refresh@_carto_jobs_watcher_loop,
#   role=⚡ _carto_jobs_watcher_loop(),
#   slice_labels=ra-workflowy-cache,ra-carto-jobs,f9-f12-handlers,core-v1-keep,
#   kind=ast,
# ]
async def _carto_jobs_watcher_loop() -> None:
    """Poll detached CARTO job JSON state and aggregate completion events."""
    while True:
        try:
            await _refresh_carto_job_tracker_once()
        except asyncio.CancelledError:
            raise
        except Exception as e:  # noqa: BLE001
            log_event(
                f"Detached CARTO job watcher loop error: {e}",
                "CARTO",
            )
        await asyncio.sleep(1.0)


# @beacon[
#   id=cache-refresh@_handler_preflight_cache_quiescence,
#   role=⚡ _handler_preflight_cache_quiescence(),
#   slice_labels=ra-workflowy-cache,ra-carto-jobs,f9-f12-handlers,core-v1-keep,
#   kind=ast,
# ]
async def _handler_preflight_cache_quiescence(
    *,
    reason: str,
    source: str,
) -> None:
    """Unified pre-flight for any user-triggered handler that mutates Workflowy.

    Cache-refresh policy (Dan, 2026-04-30):
      Every WebSocket handler that reads /nodes-export to make decisions must
      call this helper at the very top, BEFORE doing any work. It guarantees:

        1. Any in-flight CARTO_REFRESH / CARTO_BULK_APPLY workers (e.g. from
           an earlier async F12+1) have completed. Without this wait, the
           handler could read torn cache state mid-mutation. NOTE: this also
           coalesces with any cache refresh those workers triggered.

        2. A fresh /nodes-export refresh is forced and awaited to completion.
           Without this, the cache could miss the user's most recent
           Workflowy edits (made via the Workflowy GUI directly, not via
           prior MCP calls), causing reconciliation logic to either drop
           those edits silently or compute an incorrect plan.

      Cost: up to one rate-limited /nodes-export refresh (~30-60s in steady
      state, fast when warm). The queue coalesces concurrent calls, so two
      handlers firing nearly simultaneously share a single refresh.

      Internal building blocks (helpers, jobs) NEVER call this directly.
      Only outermost user-triggered handlers do. Composition rule: when one
      handler invokes another's helper internally (e.g. F12+3 calls bulk
      apply via _start_carto_bulk_visible_apply_job), the helper does NOT
      pre-flight; the outer handler's pre-flight covers everything.

    SKIP TOGGLE: when the user-controlled cache-refresh skip toggle is active,
    this entire pre-flight is bypassed — BOTH the CARTO-quiescence wait AND
    the forced /nodes-export refresh. Rationale (Dan, May 2026): the user
    is asserting "I know what I'm doing, let the operations fire freely";
    waiting for CARTO quiescence would introduce exactly the kind of delay
    the toggle exists to eliminate (especially when firing 3+ F12+1 ops
    back-to-back on non-overlapping files). User discipline replaces the
    automated safety net for the duration of the toggle.

    Args:
        reason: Human-readable label for logging.
        source: Short identifier for the requesting handler (e.g.
            "refresh_file_node:preflight", "f12_generate_markdown_file").
    """
    if _cache_refresh_should_skip():
        remaining = _cache_refresh_remaining_seconds()
        log_event(
            f"\U0001F6AB Skipping pre-flight cache quiescence (toggle ON, ~{remaining:.0f}s remaining; "
            f"reason={reason}, source={source})",
            "WS_HANDLER",
        )
        return

    # First wait for any in-flight CARTO jobs to complete. Their cascading
    # cache refreshes will be picked up by the queue below.
    await _await_carto_jobs_quiescent(reason)

    # Then force a fresh cache refresh and wait for it to settle.
    # Fail closed: any handler that calls this helper is about to make
    # decisions from /nodes-export. Continuing with a stale snapshot can
    # silently overwrite user edits, so refresh failures must abort the
    # caller rather than degrade to best-effort behavior.
    try:
        await _request_nodes_export_cache_refresh_async(
            reason=reason,
            source=source,
        )
        await _await_nodes_export_cache_quiescent(reason)
    except Exception as e:  # noqa: BLE001
        log_event(
            f"_handler_preflight_cache_quiescence: cache refresh/quiescence failed ({reason}): {e}; "
            "aborting handler to avoid stale /nodes-export state.",
            "WS_HANDLER",
        )
        raise


# @beacon[
#   id=cache-refresh@_result_indicates_workflowy_mutation,
#   role=ƒ _result_indicates_workflowy_mutation(result),
#   slice_labels=ra-workflowy-cache,f9-f12-handlers,core-v1-keep,
#   kind=ast,
# ]
def _result_indicates_workflowy_mutation(result: dict[str, Any] | None) -> bool:
    """Return True iff the result dict indicates Workflowy state was mutated.

    Used by post-flight cache-refresh logic to decide whether a
    /nodes-export refresh is necessary. If the reconciliation/operation
    didn't create/update/delete/move any Workflowy nodes, the cache is
    still consistent with Workflowy and we can skip the (rate-limited)
    refresh.

    The result dict is expected to come from one of:
      - client.refresh_file_node_beacons (returns nodes_created / _updated /
        _deleted / _moved at the top level)
      - reconcile_tree result (same field names)

    Conservative behavior: when the result is missing or shaped unexpectedly,
    treat it as "mutated" so we err on the side of refreshing. The cost is
    one extra refresh; the cost of falsely skipping is silent staleness.
    """
    if not isinstance(result, dict):
        return True

    fields = ("nodes_created", "nodes_updated", "nodes_deleted", "nodes_moved")
    found_any = False
    for f in fields:
        v = result.get(f)
        if v is None:
            continue
        found_any = True
        try:
            if int(v) > 0:
                return True
        except Exception:  # noqa: BLE001
            # Unexpected type; be conservative and assume mutation.
            return True

    if not found_any:
        # No counters present -> can't tell; be conservative.
        return True

    return False


# @beacon[
#   id=server@log_event,
#   role=ƒ log_event(message: str, component: str),
#   slice_labels=ra-logging,core-v1-keep,
#   kind=ast,
#   comment=Primary server logger: writes each line to stderr (visible under TypingMind, swallowed under Claude Code) AND appends to a per-PID file under the shared per-user log dir (broker_protocol.server_log_file), so any single MCP server stays observable regardless of host. File sink is on by default, best-effort, never raises; disable via WORKFLOWY_FILE_LOGGING=0.,
# ]
def log_event(message: str, component: str = "SERVER") -> None:
    """Log an event to stderr AND (by default) a per-process log file.

    Stderr is the historical sink. It is visible under hosts that surface a
    child process's stderr (e.g. TypingMind's PowerShell window) but is
    SWALLOWED by many embedded hosts (e.g. Claude Code), where it is the only
    sink and therefore the server runs effectively blind. To make any single
    MCP server observable regardless of host, we ALSO append each line to a
    per-PID log file under a shared per-user directory (on by default; see
    broker_protocol.server_log_file / WORKFLOWY_LOG_DIR / WORKFLOWY_FILE_LOGGING).

    Per-PID (not shared) so concurrent MCP servers — several Claude Code
    sessions plus TypingMind — never interleave into one file. Console
    behavior is unchanged, so a visible host loses nothing. File logging is
    best-effort and never raises: logging must not be able to crash the server.
    """
    timestamp = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    # 🗡️ prefix makes it easy to grep/spot in the console
    line = f"[{timestamp}] 🗡️ [{component}] {message}"
    print(line, file=sys.stderr, flush=True)
    try:
        from workflowy_mcp.broker_protocol import ensure_log_dir, server_log_file
        if ensure_log_dir() is not None:
            with open(server_log_file(), "a", encoding="utf-8") as f:
                f.write(line + "\n")
    except Exception:
        # Never let a logging failure affect server operation.
        pass


# @beacon[
#   id=server@_log,
#   role=_log,
#   slice_labels=ra-logging,
#   kind=ast,
# ]
def _log(message: str, component: str = "SERVER") -> None:
    """Unified log wrapper used throughout this server.

    Ensures all logging uses the DAGGER+DATETIME+TAG prefix and plain
    print(..., file=sys.stderr), which reliably surfaces in the MCP
    connector console (FastMCP tends to swallow standard logging output).
    """
    log_event(message, component)


# @beacon[
#   id=auto-beacon@_resolve_uuid_path_and_respond-fu2j,
#   role=⚡ _resolve_uuid_path_and_respond(target_uuid, websocket, format_mode: str),
#   slice_labels=f9-f12-handlers,ra-carto-jobs,ra-websocket,ra-reconcile,core-v1-keep,
#   kind=ast,
# ]
async def _resolve_uuid_path_and_respond(target_uuid: str | None, websocket, format_mode: str = "f3") -> None:
    """Resolve full ancestor path for target_uuid and send result back to extension.

    Implementation note (v3):
    - Uses /nodes-export cache to build parent map (all nodes in one call)
    - Walks parent_id chain from leaf to root using cached data
    - O(1) API call + O(depth) traversal = fast and reliable
    - Decodes HTML entities (&lt; &gt; &amp;) in node names for display
    
    format_mode:
      - "f3" (default): Compact mode. One line per node.
      - "f2": Full/Verbose mode. Node name, then UUID on next line, then blank line.
    """
    import html
    client = get_client()
    target = (target_uuid or "").strip()

    if not target:
        await websocket.send(json.dumps({
            "action": "uuid_path_result",
            "success": False,
            "target_uuid": target_uuid,
            "error": "No target_uuid provided",
        }))
        return
    
    # Handle virtual UUIDs (generated by GLIMPSE for mirrored nodes)
    # Format: virtual_<actual-uuid>_<parent-uuid>_<hash>
    # For mirrors: show BOTH paths (actual node + mirror location context)
    is_mirrored = False
    mirror_parent_uuid = None
    
    if target.startswith("virtual_"):
        parts = target.split("_")
        # parts[0] = "virtual", parts[1] = actual UUID, parts[2] = parent UUID, parts[3+] = hash
        if len(parts) >= 3:
            actual_uuid = parts[1]
            mirror_parent_uuid = parts[2]
            is_mirrored = True
            log_event(f"Virtual UUID detected (mirrored node): actual={actual_uuid}, mirror_parent={mirror_parent_uuid}", "UUID_RES")
            target = actual_uuid
        elif len(parts) >= 2:
            actual_uuid = parts[1]
            log_event(f"Virtual UUID detected: {target} -> extracting actual UUID: {actual_uuid}", "UUID_RES")
            target = actual_uuid
        else:
            await websocket.send(json.dumps({
                "action": "uuid_path_result",
                "success": False,
                "target_uuid": target_uuid,
                "error": f"Malformed virtual UUID: {target}",
            }))
            return

    try:
        # Fetch full account export (uses cache if available)
        export_data = await client.export_nodes(node_id=None, use_cache=True)
        all_nodes = export_data.get("nodes", []) or []
        
        # Build node lookup by ID
        nodes_by_id = {n.get("id"): n for n in all_nodes if n.get("id")}
        
        # Check if target node's ancestor chain intersects dirty set.
        # Under manual-refresh semantics, dirty IDs are **diagnostic only** and
        # must not trigger automatic /nodes-export calls. We log and continue to
        # use the existing snapshot.
        dirty_ids = client._nodes_export_dirty_ids
        if dirty_ids:
            needs_refresh = False
            if "*" in dirty_ids or target in dirty_ids:
                needs_refresh = True
            else:
                current = target
                visited_check: set[str] = set()
                while current and current not in visited_check:
                    visited_check.add(current)
                    if current in dirty_ids:
                        needs_refresh = True
                        break
                    node_dict = nodes_by_id.get(current)
                    if not node_dict:
                        break
                    current = node_dict.get("parent_id") or node_dict.get("parentId")
            if needs_refresh:
                log_event(
                    f"Path from {target} intersects dirty IDs; using existing /nodes-export "
                    "snapshot (manual refresh only)",
                    "UUID_RES",
                )

        # DEBUG: Log cache stats
        log_event(
            f"Resolving path for target_uuid: {target} (cache: {len(nodes_by_id)} nodes)",
            "UUID_RES",
        )

        # If node not found in cache, fail with a clear manual-refresh message.
        if target not in nodes_by_id:
            error_msg = (
                f"Node {target} not found in cached /nodes-export; run "
                "workflowy_refresh_nodes_export_cache from the UUID widget and retry."
            )
            log_event(error_msg, "UUID_RES")
            await websocket.send(
                json.dumps(
                    {
                        "action": "uuid_path_result",
                        "success": False,
                        "target_uuid": target_uuid,
                        "error": error_msg,
                    }
                )
            )
            return

        # Walk parent chain from target to root
        path_nodes = []
        visited: set[str] = set()
        current_id: str | None = target
        max_hops = 512
        hops = 0

        while current_id and current_id not in visited and hops < max_hops:
            visited.add(current_id)
            node_dict = nodes_by_id.get(current_id)
            
            if not node_dict:
                break
            
            # DEBUG: Log each node found
            parent_id = node_dict.get("parent_id") or node_dict.get("parentId")
            raw_name = node_dict.get("nm") or node_dict.get("name") or "Untitled"
            node_name = html.unescape(raw_name)  # Decode &lt; &gt; &amp; etc.
            log_event(f"Found node: {current_id} (name: {node_name}), parent: {parent_id}", "UUID_RES")
            
            # Store decoded name in dict for later use
            node_dict["_decoded_name"] = node_name
            path_nodes.append(node_dict)
            current_id = parent_id
            hops += 1

        path_nodes.reverse()
        
        # DEBUG: Log final path length
        log_event(f"Resolved path length: {len(path_nodes)}", "UUID_RES")

        if not path_nodes:
            log_event(f"Path resolution returned empty for {target_uuid}", "UUID_RES")
            await websocket.send(json.dumps({
                "action": "uuid_path_result",
                "success": False,
                "target_uuid": target_uuid,
                "error": f"Could not build path for node {target_uuid} (empty path after traversal)",
            }))
            return

        lines: list[str] = []
        
        # Determine which nodes are leaves vs ancestors for bullet selection
        leaf_index = len(path_nodes) - 1
        
        if format_mode == "f2":
            # FULL / VERBOSE MODE (F2-style)
            # Render name, then UUID, then blank line for every node
            for depth, node_dict in enumerate(path_nodes):
                # Use decoded name (HTML entities already unescaped)
                name = node_dict.get("_decoded_name") or "Untitled"
                node_id = node_dict.get("id") or ""
                prefix = "#" * (depth + 1)
                # Bullet: ⦿ for ancestors, • for leaf
                bullet = "•" if depth == leaf_index else "⦿"
                lines.append(f"{prefix} {bullet} {name}")
                lines.append(f"`{node_id}`")
                lines.append("")
            
            # Ending block
            lines.append("→ Use Leaf UUID:")
            lines.append(f"`{target}`")
            
        else:
            # COMPACT MODE (F3-style / Default)
            for depth, node_dict in enumerate(path_nodes):
                # Use decoded name (HTML entities already unescaped)
                name = node_dict.get("_decoded_name") or "Untitled"
                prefix = "#" * (depth + 1)
                # Bullet: ⦿ for ancestors, • for leaf
                bullet = "•" if depth == leaf_index else "⦿"
                lines.append(f"{prefix} {bullet} {name}")

            lines.append("")
            lines.append(f"→ `{target}`")

        markdown = "\n".join(lines)
        
        # If this was a mirrored node, append the mirror location context
        if is_mirrored and mirror_parent_uuid:
            # Build path for mirror parent to show where the mirror appears
            mirror_path_nodes = []
            current_id = mirror_parent_uuid
            visited_mirror: set[str] = set()
            hops_mirror = 0
            
            while current_id and current_id not in visited_mirror and hops_mirror < 512:
                visited_mirror.add(current_id)
                node_dict = nodes_by_id.get(current_id)
                
                if not node_dict:
                    break
                
                # Decode name and skip "Untitled" nodes (Workflowy mirror detritus)
                raw_name = node_dict.get("nm") or node_dict.get("name") or "Untitled"
                decoded_name = html.unescape(raw_name)
                
                if decoded_name.strip() != "Untitled":
                    # Store decoded name for later use
                    node_dict["_decoded_name"] = decoded_name
                    mirror_path_nodes.append(node_dict)
                
                parent_id = node_dict.get("parent_id") or node_dict.get("parentId")
                current_id = parent_id
                hops_mirror += 1
            
            mirror_path_nodes.reverse()
            
            if mirror_path_nodes:
                # Add separator and header
                markdown += "\n\n---\n\n"
                markdown += "**Mirror appears under:**\n\n"
                
                # Generate mirror path markdown (same format as main path)
                mirror_lines = []
                leaf_index_mirror = len(mirror_path_nodes) - 1
                
                if format_mode == "f2":
                    for depth, node_dict in enumerate(mirror_path_nodes):
                        name = node_dict.get("_decoded_name") or "Untitled"
                        node_id = node_dict.get("id") or ""
                        prefix = "#" * (depth + 1)
                        bullet = "•" if depth == leaf_index_mirror else "⦿"
                        mirror_lines.append(f"{prefix} {bullet} {name}")
                        mirror_lines.append(f"`{node_id}`")
                        mirror_lines.append("")
                else:
                    for depth, node_dict in enumerate(mirror_path_nodes):
                        name = node_dict.get("_decoded_name") or "Untitled"
                        prefix = "#" * (depth + 1)
                        bullet = "•" if depth == leaf_index_mirror else "⦿"
                        mirror_lines.append(f"{prefix} {bullet} {name}")
                
                markdown += "\n".join(mirror_lines)
        
        # UUID Explorer no longer writes persistent runtime markdown logs.
        # Historically this appended to uuid_and_glimpse_explorer/uuid_explorer.md;
        # the widget now renders/copies paths directly and the file output is
        # unnecessary noise in the installable/open-source build.
        log_event(f"UUID path resolved for {target}: {len(markdown)} chars", "UUID_RES")

        await websocket.send(json.dumps({
            "action": "uuid_path_result",
            "success": True,
            "target_uuid": target_uuid,
            "markdown": markdown,
            "path": [
                {
                    "id": node_dict.get("id"),
                    "name": node_dict.get("_decoded_name") or "Untitled",
                    "parent_id": node_dict.get("parent_id") or node_dict.get("parentId"),
                }
                for node_dict in path_nodes
            ],
        }))

    except Exception as e:  # noqa: BLE001
        log_event(f"UUID path resolution error for {target_uuid}: {e}", "UUID_RES")
        await websocket.send(json.dumps({
            "action": "uuid_path_result",
            "success": False,
            "target_uuid": target_uuid,
            "error": str(e),
        }))


# @beacon[
#   id=auto-beacon@_guess_line_number_from_name-wlsn,
#   role=ƒ _guess_line_number_from_name(file_path: str, node_name),
#   slice_labels=nexus-md-header-path,f9-f12-handlers,ra-websocket,ra-reconcile,core-v1-keep,
#   kind=ast,
# ]
def _guess_line_number_from_name(file_path: str, node_name: str | None) -> int:
    """Best-effort line-number guess for non-beacon nodes.

    Heuristic:
    - Start from the plain-text Workflowy node name provided by the extension.
    - Strip everything from the start up to (but not including) the first
      alphabetic character (tolerates multiple emojis, bullets, arrows, etc.).
    - Strip trailing tag decorations starting at the first '#'.
    - If the remaining text starts with "class" or "def", prefer a head like
      "class Name" / "def name(" when possible; otherwise fall back to the
      first identifier-like token.
    - If the resulting head is very short (<3 chars) bail out and return 1.
    - Scan the file line-by-line and return the first 1-based line index that
      contains the head as a substring. If nothing matches, return 1.
    """
    if not node_name:
        return 1

    candidate = (node_name or "").strip()
    if not candidate:
        return 1

    # 1) Strip leading non-alpha characters (emoji, bullets, arrows, punctuation).
    first_alpha_idx = None
    for idx, ch in enumerate(candidate):
        if ch.isalpha():
            first_alpha_idx = idx
            break
    if first_alpha_idx is not None:
        candidate = candidate[first_alpha_idx:].lstrip()
    else:
        # No alphabetic characters at all — nothing sensible to search for.
        return 1

    # 2) Strip trailing tag decorations starting at the first '#'.
    hash_idx = candidate.find("#")
    if hash_idx != -1:
        candidate = candidate[:hash_idx].rstrip()

    if not candidate:
        return 1

    # 3) Choose a search head based on the remaining candidate.
    head = None
    tokens = candidate.split()

    if not tokens:
        return 1

    # Special-case "class" / "def" constructs.
    if tokens[0] in ("class", "def"):
        if len(tokens) >= 2:
            if tokens[0] == "class":
                # e.g. "class ASTModel" → search for the class line.
                head = f"class {tokens[1]}"
            else:  # def
                # Prefer "def name(" pattern if present, otherwise "def name".
                name_token = tokens[1]
                if "(" in candidate:
                    head = f"def {name_token}("
                else:
                    head = f"def {name_token}"
        else:
            # Fallback: just use the keyword.
            head = tokens[0]
    else:
        # Generic case: use the first identifier-like token (letters/underscore, len>=3).
        for tok in tokens:
            if len(tok) >= 3 and any(c.isalpha() or c == "_" for c in tok):
                head = tok
                break
        # Fallback: first token if nothing matched the heuristic.
        if head is None:
            head = tokens[0]

    head = (head or "").strip()
    if len(head) < 3:
        return 1

    try:
        with open(file_path, "r", encoding="utf-8") as f:
            for lineno, line in enumerate(f, start=1):
                if head in line:
                    return lineno
    except Exception as e:  # noqa: BLE001
        log_event(f"_guess_line_number_from_name: search failed for {file_path}: {e}", "WS_HANDLER")

    return 1


# @beacon[
#   id=auto-beacon@_launch_windsurf-nrnc,
#   role=ƒ _launch_windsurf(file_path: str, line),
#   slice_labels=f9-f12-handlers,ra-websocket,nexus-path-resolution-logic,core-v1-keep,
#   kind=ast,
# ]
def _launch_windsurf(file_path: str, line: int | None = None) -> None:
    """Launch WindSurf for the given file/line on Windows.

    Uses configured executable candidates first, then standard install
    locations. Callers must provide a real on-disk file path; this helper
    intentionally does not apply machine-specific path rewrites.
    """
    import os
    import subprocess

    exe = None
    exe_candidates = get_windsurf_exe_candidates()
    for candidate in exe_candidates:
        if os.path.exists(candidate):
            exe = candidate
            break

    if not exe:
        log_event(
            f"WindSurf executable not found in any of: {exe_candidates}",
            "WS_HANDLER",
        )
        raise FileNotFoundError("Windsurf.exe not found in configured or standard install locations")

    resolved_file_path = os.path.abspath(os.path.expandvars(os.path.expanduser(file_path)))
    if not os.path.exists(resolved_file_path):
        log_event(f"WindSurf target path does not exist: {resolved_file_path}", "WS_HANDLER")
        raise FileNotFoundError(f"Windsurf target path not found: {resolved_file_path}")

    if line is not None and isinstance(line, int) and line > 0:
        ws_args = ["-g", f"{resolved_file_path}:{line}"]
    else:
        ws_args = ["-r", resolved_file_path]

    try:
        subprocess.Popen(
            [exe] + ws_args,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            creationflags=subprocess.CREATE_NEW_PROCESS_GROUP if os.name == 'nt' else 0,
        )
        log_event(
            f"Launched WindSurf for {resolved_file_path} (line={line}) args={ws_args}",
            "WS_HANDLER",
        )
    except Exception as e:  # noqa: BLE001
        log_event(f"Failed to launch WindSurf for {resolved_file_path}: {e}", "WS_HANDLER")
        raise


# @beacon[
#   id=auto-beacon@_maybe_create_ast_beacon_from_tags-adiu,
#   role=⚡ _maybe_create_ast_beacon_from_tags(client, node_id: str, node_name),
#   slice_labels=f9-f12-handlers,ra-websocket,ra-reconcile,core-v1-keep,nexus--tags,
#   kind=ast,
# ]
async def _maybe_create_ast_beacon_from_tags(
    client: "WorkFlowyClient",
    node_id: str,
    node_name: str | None,
) -> dict[str, Any] | None:
    """Attempt AST-beacon auto-creation for an AST node with trailing #tags.

    Conditions for activation:
    - Node's note contains an AST_QUALNAME: line (Python Cartographer AST node).
    - Node's note does NOT contain an existing BEACON metadata block
      (no "BEACON (" or "@beacon[" in the note).
    - The Workflowy node name has one or more trailing tokens starting with
      '#', which we treat as tags.

    On success, this edits the underlying Python file in-place by inserting a
    minimal @beacon[...] block immediately above any decorators for the AST
    node (or above the def/class line if there are no decorators) and returns
    a small result dict. Returns None when conditions are not met so the
    caller can fall back to normal F12 behavior (per-file refresh).
    """
    log_event(
        f"_maybe_create_ast_beacon_from_tags: enter node_id={node_id} node_name={node_name!r}",
        "WS_HANDLER",
    )

    # Use /nodes-export snapshot from the client's cache so we can inspect
    # the node's note without any additional API calls, but never trigger a
    # fresh /nodes-export call from this helper. If the cache is unavailable,
    # we simply skip the AST auto-beacon path and fall back to normal F12.
    try:
        all_nodes = client._get_nodes_export_cache_nodes()
        nodes_by_id: dict[str, dict[str, Any]] = {
            str(n.get("id")): n for n in all_nodes if n.get("id")
        }
    except Exception as e:  # noqa: BLE001
        log_event(
            f"_maybe_create_ast_beacon_from_tags: nodes-export cache unavailable: {e}",
            "WS_HANDLER",
        )
        return None

    node = nodes_by_id.get(str(node_id))
    if not node:
        log_event(
            f"_maybe_create_ast_beacon_from_tags: skipping – node_id {node_id} not found in cache",
            "WS_HANDLER",
        )
        return None

    note_val = node.get("note") or node.get("no") or ""
    if not isinstance(note_val, str):
        log_event(
            "_maybe_create_ast_beacon_from_tags: skipping – note is not a string",
            "WS_HANDLER",
        )
        return None

    # Determine AST vs beacon metadata using strict header patterns so that
    # docstrings that merely *mention* @beacon[...] do not block auto-creation.
    lines = note_val.splitlines()

    # AST detection: Cartographer always writes AST_QUALNAME on the first
    # non-empty line of the note for AST-backed nodes.
    first_nonempty = ""
    for ln in lines:
        stripped_ln = ln.strip()
        if stripped_ln:
            first_nonempty = stripped_ln
            break
    has_ast = first_nonempty.startswith("AST_QUALNAME:")

    # Beacon detection: true BEACON metadata appears as a header block
    # starting with a BEACON line, followed (after skipping blank lines)
    # by an id: ... line. This avoids treating prose mentions of
    # "BEACON (AST)" or "@beacon[...]" as real metadata.
    nonempty = [ln.strip() for ln in lines if ln.strip()]
    has_beacon = False
    for i, ln in enumerate(nonempty):
        if ln.startswith("BEACON"):
            # Look for next non-empty line and require id: ...
            for j in range(i + 1, len(nonempty)):
                nxt = nonempty[j]
                if not nxt:
                    continue
                if nxt.lower().startswith("id:"):
                    has_beacon = True
                break
            if has_beacon:
                break

    log_event(
        f"_maybe_create_ast_beacon_from_tags: note_flags ast={has_ast} beacon={has_beacon}",
        "WS_HANDLER",
    )

    # Require AST metadata and no existing beacon metadata in the note.
    if not has_ast:
        log_event(
            "_maybe_create_ast_beacon_from_tags: skipping – no AST_QUALNAME in note",
            "WS_HANDLER",
        )
        return None
    if has_beacon:
        log_event(
            "_maybe_create_ast_beacon_from_tags: skipping – beacon metadata already present",
            "WS_HANDLER",
        )
        return None

    ast_qualname: str | None = None
    if first_nonempty and first_nonempty.startswith("AST_QUALNAME:"):
        ast_qualname = first_nonempty.split(":", 1)[1].strip() or None
    if not ast_qualname:
        log_event(
            "_maybe_create_ast_beacon_from_tags: skipping – failed to parse AST_QUALNAME",
            "WS_HANDLER",
        )
        return None

    # Extract trailing #tags from the node name.
    tags: list[str] = []
    if node_name:
        parts = str(node_name).strip().split()
        acc: list[str] = []
        for tok in reversed(parts):
            if tok.startswith("#") and len(tok) > 1:
                acc.append(tok[1:])  # drop leading '#'
            else:
                break
        tags = list(reversed(acc))

    log_event(
        f"_maybe_create_ast_beacon_from_tags: extracted_tags={tags}",
        "WS_HANDLER",
    )

    if not tags:
        # No manual tags to convert into a beacon – fall back to normal F12 behavior.
        log_event(
            "_maybe_create_ast_beacon_from_tags: skipping – no trailing #tags in node_name",
            "WS_HANDLER",
        )
        return None

    # Resolve source file and AST line via existing beacon_get_code_snippet AST path.
    try:
        log_event(
            f"_maybe_create_ast_beacon_from_tags: calling beacon_get_code_snippet for node_id={node_id}",
            "WS_HANDLER",
        )
        snippet_result = await client.beacon_get_code_snippet(  # type: ignore[attr-defined]
            beacon_node_id=str(node_id),
            context=0,
        )
    except Exception as e:  # noqa: BLE001
        log_event(
            f"_maybe_create_ast_beacon_from_tags: beacon_get_code_snippet failed for {node_id}: {e}",
            "WS_HANDLER",
        )
        return None

    if not isinstance(snippet_result, dict) or not snippet_result.get("success"):
        log_event(
            "_maybe_create_ast_beacon_from_tags: skipping – beacon_get_code_snippet returned failure",
            "WS_HANDLER",
        )
        return None

    file_path = snippet_result.get("file_path")
    if not file_path or not isinstance(file_path, str):
        log_event(
            "_maybe_create_ast_beacon_from_tags: skipping – invalid file_path in snippet_result",
            "WS_HANDLER",
        )
        return None

    from pathlib import Path

    if Path(file_path).suffix.lower() != ".py":
        # Only Python AST nodes are supported for this auto-beacon path.
        log_event(
            f"_maybe_create_ast_beacon_from_tags: skipping – non-.py file {file_path}",
            "WS_HANDLER",
        )
        return None

    core_start_line = (
        snippet_result.get("core_start_line")
        or snippet_result.get("start_line")
    )
    if not isinstance(core_start_line, int) or core_start_line <= 0:
        log_event(
            "_maybe_create_ast_beacon_from_tags: skipping – invalid core_start_line",
            "WS_HANDLER",
        )
        return None

    log_event(
        f"_maybe_create_ast_beacon_from_tags: resolved file_path={file_path!r} core_start_line={core_start_line}",
        "WS_HANDLER",
    )

    # Read file contents.
    try:
        with open(file_path, "r", encoding="utf-8") as f:
            lines = f.read().splitlines()
    except Exception as e:  # noqa: BLE001
        log_event(
            f"_maybe_create_ast_beacon_from_tags: failed to read {file_path}: {e}",
            "WS_HANDLER",
        )
        return {
            "success": False,
            "file_path": file_path,
            "error": f"Failed to read source file: {e}",
        }

    n_lines = len(lines)
    ast_line_idx = min(max(core_start_line, 1), n_lines) - 1  # 0-based index

    # Choose insertion point: immediately above any decorator block, else on the
    # def/class line returned by the AST outline.
    insert_idx = ast_line_idx
    j = ast_line_idx - 1
    top_decorator_idx: int | None = None
    while j >= 0:
        stripped = lines[j].lstrip()
        if not stripped:
            j -= 1
            continue
        if stripped.startswith("@"):  # decorator line
            top_decorator_idx = j
            j -= 1
            continue
        # Stop on first non-blank, non-decorator line.
        break
    if top_decorator_idx is not None:
        insert_idx = top_decorator_idx

    # Lightweight guard: if there is already an @beacon[ very close above,
    # skip auto-creation to avoid accidental duplicates when the Workflowy
    # note has not yet been refreshed.
    for k in range(max(0, insert_idx - 8), insert_idx):
        if "@beacon[" in lines[k]:
            log_event(
                "_maybe_create_ast_beacon_from_tags: skipping – existing @beacon[ found near insertion point",
                "WS_HANDLER",
            )
            return None

    # Build beacon id & slice_labels from tags.
    import secrets

    def _random_suffix(length: int = 4) -> str:
        alphabet = "0123456789abcdef"
        return "".join(secrets.choice(alphabet) for _ in range(length))

    first_tag = tags[0]
    suffix = _random_suffix()
    beacon_id = f"{first_tag}@{suffix}"
    slice_labels = ",".join(tags)

    # Match indentation of the AST node / decorators so the beacon comment
    # lives in the correct block (inside the class/function), not at column 0.
    base_line = lines[insert_idx] if 0 <= insert_idx < n_lines else ""
    indent = base_line[: len(base_line) - len(base_line.lstrip())]

    beacon_block = [
        f"{indent}# @beacon[",
        f"{indent}#   id={beacon_id},",
        f"{indent}#   slice_labels={slice_labels},",
        f"{indent}# ]",
    ]

    new_lines = lines[:insert_idx] + beacon_block + lines[insert_idx:]

    try:
        with open(file_path, "w", encoding="utf-8") as f:
            f.write("\n".join(new_lines))
            f.write("\n")
    except Exception as e:  # noqa: BLE001
        log_event(
            f"_maybe_create_ast_beacon_from_tags: failed to write updated {file_path}: {e}",
            "WS_HANDLER",
        )
        return {
            "success": False,
            "file_path": file_path,
            "error": f"Failed to write updated file: {e}",
        }

    log_event(
        "AST auto-beacon created: id="
        f"{beacon_id} ast_qualname={ast_qualname} file={file_path} tags={tags}",
        "WS_HANDLER",
    )

    return {
        "success": True,
        "mode": "ast_beacon_created",
        "file_path": file_path,
        "ast_qualname": ast_qualname,
        "beacon_id": beacon_id,
        "tags": tags,
    }


# @beacon[
#   id=auto-beacon@_handle_refresh_file_node-7irr,
#   role=⚡ _handle_refresh_file_node(data, websocket),
#   slice_labels=ra-notes,ra-notes-cartographer,f9-f12-handlers,ra-carto-jobs,ra-websocket,ra-reconcile,nexus-path-resolution-logic,core-v1-keep,
#   kind=ast,
# ]
async def _handle_refresh_file_node(data: dict[str, Any], websocket) -> None:
    """Handle F12-driven request to refresh a Cartographer FILE/AST/beacon node.

    This is the WebSocket entry point for F12 refresh; it delegates directly to
    client.refresh_file_node_beacons (for synchronous paths) or to
    _start_carto_refresh_job (for detached CARTO_REFRESH jobs).

    Behavior matrix:
    - True FILE node + carto_async=true: launch detached CARTO_REFRESH job
      via _start_carto_refresh_job. The job worker sets cache_refresh_required
      so the job tracker schedules a /nodes-export refresh on completion.
    - True FILE node + sync: refresh_file_node_beacons synchronously, then
      explicitly schedule a /nodes-export cache refresh after.
    - AST/beacon node + carto_async=true: run synchronous beacon update first,
      then launch detached CARTO_REFRESH job (worker handles cache refresh).
    - AST/beacon node + sync: run synchronous beacon update + per-file refresh,
      then explicitly schedule a /nodes-export cache refresh after.

    Cache-refresh policy (Dan, 2026-04-30, REVISED):
      This handler is the OUTERMOST owner of cache refreshes for its operation.

      Pre-flight: MANDATORY for ALL paths (FILE-node + AST-node, sync + async).
      Reason: refresh_file_node_beacons reads /nodes-export cache to:
        (a) resolve descendant UUIDs to enclosing FILE nodes,
        (b) resolve relative Path:/Root: notes to absolute disk paths,
        (c) build the in-memory "ether_root" used as the reconciliation
           target against the disk-derived source tree.
      If the cache is stale, the reconciliation may MISS the user's
      most recent Workflowy edits in OTHER nodes of the same file, and
      the resulting plan could overwrite/delete those edits. The Electron
      payload (node_name, node_note) is the source of truth ONLY for the
      ONE node the user pressed F12 on; the rest of the file's nodes still
      come from cache for reconciliation purposes. Pay the rate-limit cost
      to avoid silent data loss.

      Post-flight: schedule /nodes-export refresh (sync paths) OR rely on
      cache_refresh_required flag on the spawned CARTO job (async paths).
      Either way, the cache reflects post-mutation state by the time the
      next operation runs.
    """
    node_id = data.get("node_id") or data.get("target_uuid") or data.get("uuid")
    node_name = data.get("node_name") or ""

    # EXPLICIT-LINE FAST PATH (Option C ambiguity picker, Dan June 2026):
    # When the duplicate-sibling MD_PATH picker resolves on the client side,
    # it sends back the chosen candidate's concrete file_path + line so we can
    # open WindSurf directly, skipping all node->line resolution (which is
    # exactly what was ambiguous). Both fields must be present; otherwise we
    # fall through to the normal node_id resolution below.
    explicit_line = data.get("explicit_line")
    explicit_file_path = data.get("explicit_file_path")
    if (
        isinstance(explicit_line, int)
        and explicit_line > 0
        and isinstance(explicit_file_path, str)
        and explicit_file_path.strip()
    ):
        chosen_path = explicit_file_path
        try:
            from .client.api_client_nexus import normalize_cartographer_path  # local import to avoid cycles

            normalized = normalize_cartographer_path(chosen_path) or chosen_path
            if not os.path.exists(normalized):
                await websocket.send(
                    json.dumps(
                        {
                            "action": "open_node_in_windsurf_result",
                            "success": False,
                            "node_id": node_id,
                            "file_path": normalized,
                            "line": explicit_line,
                            "error": (
                                "Resolved source path does not exist on disk after normalization; "
                                "refusing to launch WindSurf."
                            ),
                        }
                    )
                )
                return
            chosen_path = normalized
        except Exception:
            # Best-effort normalization; fall back to the raw explicit path.
            pass
        try:
            _launch_windsurf(chosen_path, explicit_line)
            await websocket.send(
                json.dumps(
                    {
                        "action": "open_node_in_windsurf_result",
                        "success": True,
                        "node_id": node_id,
                        "file_path": chosen_path,
                        "line": explicit_line,
                        "beacon_mode": False,
                        "explicit_line": True,
                    }
                )
            )
        except Exception as e:  # noqa: BLE001
            await websocket.send(
                json.dumps(
                    {
                        "action": "open_node_in_windsurf_result",
                        "success": False,
                        "node_id": node_id,
                        "file_path": chosen_path,
                        "line": explicit_line,
                        "error": f"Failed to launch WindSurf: {e}",
                    }
                )
            )
        return

    if not node_id:
        await websocket.send(
            json.dumps(
                {
                    "action": "refresh_file_node_result",
                    "success": False,
                    "error": "No node_id provided in refresh_file_node payload",
                }
            )
        )
        return

    # Pre-flight (Dan, 2026-04-30, REVISED): mandatory for ALL F12+1 paths.
    # See _handler_preflight_cache_quiescence docstring for rationale.
    await _handler_preflight_cache_quiescence(
        reason=f"refresh_file_node preflight for {node_id}",
        source="refresh_file_node:preflight",
    )

    client = get_client()

    # Opportunistically patch the /nodes-export cache name for this node, if provided,
    # so auto-beacon and Cartographer can see fresh tags without requiring a full
    # cache refresh. This must never affect F12 behavior; failures are logged only.
    if node_name:
        try:
            await client.update_cached_node_name(
                node_id=str(node_id),
                new_name=str(node_name),
            )
        except Exception as e:  # noqa: BLE001
            log_event(
                f"_handle_refresh_file_node: update_cached_node_name failed for {node_id}: {e}",
                "WS_HANDLER",
            )

    # Decide whether this node is a FILE node (note starts with Path:/Root:)
    # vs an AST/heading node. For FILE nodes we bypass beacon update entirely
    # and go straight to a single per-file refresh (sync or async).
    note_for_classification = data.get("node_note")
    if note_for_classification is None:
        # Fallback: read from cached /nodes-export
        all_nodes_for_note = client._get_nodes_export_cache_nodes()
        nodes_by_id_for_note: dict[str, dict[str, Any]] = {
            str(n.get("id")): n for n in all_nodes_for_note if n.get("id")
        }
        node_for_note = nodes_by_id_for_note.get(str(node_id))
        if node_for_note:
            note_for_classification = str(node_for_note.get("note") or node_for_note.get("no") or "")
        else:
            note_for_classification = ""
    else:
        note_for_classification = str(note_for_classification)

    is_file_node = False
    if isinstance(note_for_classification, str):
        for line in note_for_classification.splitlines():
            stripped = line.strip()
            if stripped.startswith("Path:") or stripped.startswith("Root:"):
                is_file_node = True
                break

    # Async CARTO_REFRESH path is only valid for true FILE nodes. For AST/beacon
    # nodes we must run the synchronous update-beacon pipeline so that source
    # code and Workflowy metadata stay in lockstep.
    # NOTE: pre-flight cache refresh + quiescent wait already happened at the
    # top of this handler; no second wait needed here.
    if is_file_node and data.get("carto_async"):
        async_result = await _start_carto_refresh_job(root_uuid=str(node_id), mode="file")
        payload: dict[str, Any] = {
            "action": "refresh_file_node_result",
            "node_id": node_id,
        }
        if isinstance(async_result, dict):
            payload.update(async_result)
        await websocket.send(json.dumps(payload))
        return

    if is_file_node:
        # FILE node (no async requested): skip beacon update entirely; perform a
        # single per-file Cartographer refresh only once.
        # NOTE: pre-flight cache refresh + quiescent wait already happened at
        # the top of this handler; no second wait needed here.
        try:
            result = await client.refresh_file_node_beacons(
                file_node_id=node_id,
                dry_run=False,
            )
        except Exception as e:  # noqa: BLE001
            log_event(
                f"_handle_refresh_file_node: refresh_file_node_beacons failed for {node_id}: {e}",
                "WS_HANDLER",
            )
            await websocket.send(
                json.dumps(
                    {
                        "action": "refresh_file_node_result",
                        "success": False,
                        "node_id": node_id,
                        "error": f"Failed to refresh file node {node_id}: {e}",
                    }
                )
            )
            return

        if not isinstance(result, dict):
            result = {"success": False, "error": "refresh_file_node_beacons returned non-dict"}

        # Post-flight cache refresh (Dan, 2026-04-30, REVISED): only when the
        # reconciliation actually mutated Workflowy state. See AST-node sync
        # path below for the same logic and rationale.
        cache_refresh_request: dict[str, Any] | None = None
        mutated = _result_indicates_workflowy_mutation(result)
        if mutated:
            try:
                cache_refresh_request = await _request_nodes_export_cache_refresh_async(
                    reason=f"FILE-node F12 completed for {node_id}",
                    source="refresh_file_node:file",
                )
            except Exception as e:  # noqa: BLE001
                log_event(
                    f"_handle_refresh_file_node: failed to schedule async cache refresh for {node_id}: {e}",
                    "WS_HANDLER",
                )
                cache_refresh_request = {"success": False, "error": str(e)}
        else:
            log_event(
                f"FILE-node F12 for {node_id} produced no Workflowy mutations "
                "(stats all zero); skipping post-flight cache refresh.",
                "WS_HANDLER",
            )
            cache_refresh_request = {
                "success": True,
                "skipped": True,
                "reason": "no_workflowy_mutation",
            }

        result["action"] = "refresh_file_node_result"
        result["node_id"] = node_id
        result["cache_refresh_request"] = cache_refresh_request
        result["cache_refresh_requested"] = bool(
            isinstance(cache_refresh_request, dict) and cache_refresh_request.get("success")
            and not cache_refresh_request.get("skipped")
        )
        await websocket.send(json.dumps(result))
        return

    # Special-case: AST/beacon node with metadata/tags in name/note.
    # Use the new update_beacon_from_node method which supports Python/JS/TS/Markdown.
    # This handles:
    # - Creating beacons from tags for AST nodes (all languages)
    # - Updating existing beacon metadata from note changes
    # - Local cache sync (name + note)
    beacon_update_result: dict[str, Any] | None = None
    try:
        # Get the node's current note from WebSocket payload (fresh from DOM).
        # Only fall back to cache if not provided.
        note_val = data.get("node_note")
        if note_val is None:
            # Fallback to cache for backwards compatibility
            all_nodes_for_note = client._get_nodes_export_cache_nodes()
            nodes_by_id_for_note: dict[str, dict[str, Any]] = {
                str(n.get("id")): n for n in all_nodes_for_note if n.get("id")
            }
            node_for_note = nodes_by_id_for_note.get(str(node_id))
            if node_for_note:
                note_val = str(node_for_note.get("note") or node_for_note.get("no") or "")
            else:
                note_val = ""
        else:
            note_val = str(note_val)

        # Call the new unified beacon update method (supports Python/JS/TS/Markdown).
        # The handler owns the FILE refresh below, so suppress the helper's
        # auto-refresh to avoid double disk→Workflowy reconciliation for
        # AST-node F12+1.
        beacon_update_result = await client.update_beacon_from_node(
            node_id=str(node_id),
            name=str(node_name),
            note=note_val,
            skip_auto_refresh=True,
        )
    except Exception as e:  # noqa: BLE001
        log_event(
            f"_handle_refresh_file_node: update_beacon_from_node failed for {node_id}: {e}",
            "WS_HANDLER",
        )
        beacon_update_result = None

    # After synchronous beacon update for AST nodes, trigger a FILE-level
    # refresh either synchronously or via a CARTO_REFRESH job, depending on
    # whether the client requested async behavior.
    if data.get("carto_async"):
        # Use the same CARTO_REFRESH file job path as FILE-node F12, but
        # allow the root_uuid to be a descendant; refresh_file_node_beacons
        # will resolve the enclosing FILE node.
        async_result = await _start_carto_refresh_job(root_uuid=str(node_id), mode="file")
        payload: dict[str, Any] = {
            "action": "refresh_file_node_result",
            "node_id": node_id,
            "beacon_update": beacon_update_result,
        }
        if isinstance(async_result, dict):
            payload.update(async_result)
        await websocket.send(json.dumps(payload))
        return

    # Default path for non-FILE nodes when async is not requested:
    # per-file Cartographer refresh in Workflowy. This is synchronous but
    # limited to a single file, so it should remain reasonably fast even
    # for large codebases.
    try:
        result = await client.refresh_file_node_beacons(
            file_node_id=node_id,
            dry_run=False,
        )
        if not isinstance(result, dict):
            result = {"success": False, "error": "refresh_file_node_beacons returned non-dict"}

        # Post-flight cache refresh (Dan, 2026-04-30, REVISED): schedule a
        # /nodes-export cache refresh after the synchronous AST-node F12 path
        # completes -- BUT only when the reconciliation actually mutated
        # Workflowy state. If stats show zero creates/updates/deletes/moves,
        # the cache is still up-to-date from the pre-flight refresh and a
        # post-flight is wasted (~30-60s of rate-limit pain for nothing).
        cache_refresh_request: dict[str, Any] | None = None
        mutated = _result_indicates_workflowy_mutation(result)
        if mutated:
            try:
                cache_refresh_request = await _request_nodes_export_cache_refresh_async(
                    reason=f"AST-node F12 completed for {node_id}",
                    source="refresh_file_node:ast",
                )
            except Exception as e:  # noqa: BLE001
                log_event(
                    f"_handle_refresh_file_node: failed to schedule async cache refresh for {node_id}: {e}",
                    "WS_HANDLER",
                )
                cache_refresh_request = {"success": False, "error": str(e)}
        else:
            log_event(
                f"AST-node F12 for {node_id} produced no Workflowy mutations "
                "(stats all zero); skipping post-flight cache refresh.",
                "WS_HANDLER",
            )
            cache_refresh_request = {
                "success": True,
                "skipped": True,
                "reason": "no_workflowy_mutation",
            }

        # Forward result back to the extension (success + counts or error),
        # and include any beacon_update_result for additional context.
        result["action"] = "refresh_file_node_result"
        result["node_id"] = node_id
        if beacon_update_result is not None:
            result["beacon_update"] = beacon_update_result
        result["cache_refresh_request"] = cache_refresh_request
        result["cache_refresh_requested"] = bool(
            isinstance(cache_refresh_request, dict) and cache_refresh_request.get("success")
            and not cache_refresh_request.get("skipped")
        )
        await websocket.send(json.dumps(result))

    except Exception as e:  # noqa: BLE001
        log_event(
            f"_handle_refresh_file_node: refresh_file_node_beacons failed for {node_id}: {e}",
            "WS_HANDLER",
        )
        await websocket.send(
            json.dumps(
                {
                    "action": "refresh_file_node_result",
                    "success": False,
                    "node_id": node_id,
                    "error": f"Failed to refresh file node {node_id}: {e}",
                }
            )
        )


# @beacon[
#   id=auto-beacon@_handle_refresh_folder_node-tgyl,
#   role=⚡ _handle_refresh_folder_node(data, websocket),
#   slice_labels=ra-notes,ra-notes-cartographer,f9-f12-handlers,ra-carto-jobs,ra-websocket,ra-reconcile,nexus-path-resolution-logic,core-v1-keep,
#   kind=ast,
# ]
async def _handle_refresh_folder_node(data: dict[str, Any], websocket) -> None:
    """Handle F12-driven request to refresh a Cartographer FOLDER subtree.

    New behavior (NEXUS Core v1 async F12):
    - If data.carto_async is truthy, we launch a detached CARTO_REFRESH job
      via _start_carto_refresh_job(mode="folder") and return a small
      result containing job_id / mode / root_uuid.
    - Otherwise, we fall back to the legacy synchronous behavior using
      refresh_folder_cartographer_sync.
    """
    node_id = data.get("node_id") or data.get("target_uuid") or data.get("uuid")

    if not node_id:
        await websocket.send(
            json.dumps(
                {
                    "action": "refresh_folder_node_result",
                    "success": False,
                    "error": "No node_id provided in refresh_folder_node payload",
                }
            )
        )
        return

    # Async CARTO_REFRESH path when requested by the client.
    if data.get("carto_async"):
        await _await_nodes_export_cache_quiescent(
            f"refresh_folder_node async launch for {node_id}",
        )
        async_result = await _start_carto_refresh_job(root_uuid=str(node_id), mode="folder")
        payload: dict[str, Any] = {
            "action": "refresh_folder_node_result",
            "node_id": node_id,
        }
        if isinstance(async_result, dict):
            payload.update(async_result)
        await websocket.send(json.dumps(payload))
        return

    client = get_client()

    try:
        await _await_nodes_export_cache_quiescent(
            f"refresh_folder_node sync path for {node_id}",
        )
        result = await client.refresh_folder_cartographer_sync(
            folder_node_id=node_id,
            dry_run=False,
        )
        if not isinstance(result, dict):
            result = {"success": False, "error": "refresh_folder_cartographer_sync returned non-dict"}

        cache_refresh_request: dict[str, Any] | None = None
        try:
            cache_refresh_request = await _request_nodes_export_cache_refresh_async(
                reason=f"FOLDER-node F12 completed for {node_id}",
                source="refresh_folder_node:folder",
            )
        except Exception as e:  # noqa: BLE001
            log_event(
                f"_handle_refresh_folder_node: failed to schedule async cache refresh for {node_id}: {e}",
                "WS_HANDLER",
            )
            cache_refresh_request = {"success": False, "error": str(e)}

        result["action"] = "refresh_folder_node_result"
        result["node_id"] = node_id
        result["cache_refresh_request"] = cache_refresh_request
        result["cache_refresh_requested"] = bool(
            isinstance(cache_refresh_request, dict) and cache_refresh_request.get("success")
        )
        await websocket.send(json.dumps(result))

    except Exception as e:  # noqa: BLE001
        log_event(
            f"_handle_refresh_folder_node: refresh_folder_cartographer_sync failed for {node_id}: {e}",
            "WS_HANDLER",
        )
        await websocket.send(
            json.dumps(
                {
                    "action": "refresh_folder_node_result",
                    "success": False,
                    "node_id": node_id,
                    "error": f"Failed to refresh folder subtree {node_id}: {e}",
                }
            )
        )


# @beacon[
#   id=auto-beacon@_handle_open_node_in_windsurf-3j45,
#   role=⚡ _handle_open_node_in_windsurf(data, websocket),
#   slice_labels=nexus-md-header-path,f9-f12-handlers,ra-websocket,nexus-path-resolution-logic,core-v1-keep,
#   kind=ast,
# ]
async def _handle_open_node_in_windsurf(data: dict[str, Any], websocket) -> None:
    """Handle F10-driven request to open code in WindSurf for a Workflowy node.

    Behaviour:
    - First attempt: treat node_id as a Cartographer beacon and call
      beacon_get_code_snippet(...) to obtain (file_path, start_line).
    - Fallback: call refresh_file_node_beacons(dry_run=True) starting from
      the same UUID to resolve the enclosing FILE node and its Path: ...
      note, but without writing anything back to Workflowy.
    - For non-beacon nodes (or when no specific line is known), make a
      best-effort guess at the line number by searching the file for a
      function-like head derived from node_name.
    - Finally, launch WindSurf with -g file:line (or -r file for line=1).
    """
    node_id = data.get("node_id") or data.get("target_uuid") or data.get("uuid")
    node_name = data.get("node_name") or ""

    if not node_id:
        await websocket.send(
            json.dumps(
                {
                    "action": "open_node_in_windsurf_result",
                    "success": False,
                    "error": "No node_id provided in open_node_in_windsurf payload",
                }
            )
        )
        return

    client = get_client()
    file_path: str | None = None
    line_number: int | None = None
    beacon_mode = False
    node_has_md_path = False  # set True when the node carries MD_PATH metadata

    # 1) Beacon-aware fast path: if this UUID corresponds to a beacon node,
    # reuse the existing snippet resolution to get file + line directly.
    try:
        snippet_result = await client.beacon_get_code_snippet(beacon_node_id=node_id, context=10)
        if isinstance(snippet_result, dict) and snippet_result.get("success"):
            file_path = snippet_result.get("file_path")
            # Use beacon_line (the @beacon tag line) for direct navigation.
            # This points to the exact beacon tag, independent of context/core.
            beacon_line = snippet_result.get("beacon_line")
            if isinstance(beacon_line, int) and beacon_line > 0:
                line_number = beacon_line
            else:
                # Fallback to start_line if beacon_line unavailable (legacy/non-beacon)
                start_line = snippet_result.get("start_line") or snippet_result.get("end_line")
                if isinstance(start_line, int) and start_line > 0:
                    line_number = start_line
            beacon_mode = True
    except Exception as e:  # noqa: BLE001
        # AMBIGUOUS MARKDOWN NODE (Option C, Dan June 2026): the node's MD_PATH
        # chain matched multiple sibling headings AND we could not auto-pick by
        # ordinal (e.g. cache/disk out of sync, or no ordinal available). Do NOT
        # silently fall through to the blind first-name-match guess (the old
        # bug that always jumped to the first duplicate). Surface an honest,
        # picker-friendly result to the widget and STOP.
        amb_candidates = getattr(e, "candidates", None)
        if amb_candidates:
            log_event(
                f"open_node_in_windsurf: ambiguous MD_PATH for {node_id}: {e}",
                "WS_HANDLER",
            )
            await websocket.send(
                json.dumps(
                    {
                        "action": "open_node_in_windsurf_result",
                        "success": False,
                        "node_id": node_id,
                        "error_code": "ambiguous_md_path",
                        "file_path": getattr(e, "file_path", None),
                        "candidates": amb_candidates,
                        "error": str(e),
                    }
                )
            )
            return
        log_event(
            f"open_node_in_windsurf: beacon_get_code_snippet failed for {node_id}: {e}",
            "WS_HANDLER",
        )

    # 2) Fallback: dry-run file-level refresh to locate the enclosing FILE node
    # and its Path: ... note, without mutating Workflowy.
    if not file_path:
        try:
            refresh_result = await client.refresh_file_node_beacons(
                file_node_id=node_id,
                dry_run=True,
            )
            if not isinstance(refresh_result, dict) or not refresh_result.get("success"):
                await websocket.send(
                    json.dumps(
                        {
                            "action": "open_node_in_windsurf_result",
                            "success": False,
                            "node_id": node_id,
                            "error": refresh_result.get("error")
                            if isinstance(refresh_result, dict)
                            else "refresh_file_node_beacons(dry_run=True) failed",
                        }
                    )
                )
                return
            file_path = refresh_result.get("source_path")
        except Exception as e:  # noqa: BLE001
            log_event(
                f"open_node_in_windsurf: refresh_file_node_beacons(dry_run=True) failed for {node_id}: {e}",
                "WS_HANDLER",
            )
            await websocket.send(
                json.dumps(
                    {
                        "action": "open_node_in_windsurf_result",
                        "success": False,
                        "node_id": node_id,
                        "error": f"Failed to resolve source file for node {node_id}: {e}",
                    }
                )
            )
            return

    if not file_path:
        await websocket.send(
            json.dumps(
                {
                    "action": "open_node_in_windsurf_result",
                    "success": False,
                    "node_id": node_id,
                    "error": "Could not determine source file path for node",
                }
            )
        )
        return

    # Normalize the path before launching WindSurf (critical for laptop vs workstation).
    # We intentionally fail closed: if the mapped path does not exist, do NOT open
    # WindSurf with a phantom E:\... path (it will appear as an empty buffer).
    try:
        from .client.api_client_nexus import normalize_cartographer_path  # local import to avoid cycles

        normalized = normalize_cartographer_path(file_path) or file_path
        if not os.path.exists(normalized):
            await websocket.send(
                json.dumps(
                    {
                        "action": "open_node_in_windsurf_result",
                        "success": False,
                        "node_id": node_id,
                        "file_path": normalized,
                        "line": line_number,
                        "error": (
                            "Resolved source path does not exist on disk after normalization; "
                            "refusing to launch WindSurf."
                        ),
                    }
                )
            )
            return
        file_path = normalized
    except Exception:
        # Best-effort only; if normalization fails, continue with original path.
        pass

    # 3) If we still do not have a concrete line number (non-beacon case),
    # perform a very lightweight in-file search using the node_name hint.
    if not line_number or not isinstance(line_number, int) or line_number <= 0:
        line_number = _guess_line_number_from_name(file_path, node_name)

    # 4) Launch WindSurf
    try:
        _launch_windsurf(file_path, line_number)
        await websocket.send(
            json.dumps(
                {
                    "action": "open_node_in_windsurf_result",
                    "success": True,
                    "node_id": node_id,
                    "file_path": file_path,
                    "line": line_number,
                    "beacon_mode": beacon_mode,
                }
            )
        )
    except Exception as e:  # noqa: BLE001
        await websocket.send(
            json.dumps(
                {
                    "action": "open_node_in_windsurf_result",
                    "success": False,
                    "node_id": node_id,
                    "file_path": file_path,
                    "line": line_number,
                    "error": f"Failed to launch WindSurf: {e}",
                }
            )
        )


# @beacon[
#   id=auto-beacon@_handle_generate_markdown_file-k4m2,
#   role=⚡ _handle_generate_markdown_file(data, websocket),
#   slice_labels=f9-f12-handlers,nexus-md-header-path,ra-websocket,nexus-path-resolution-logic,carto-rev-markdown-full,core-v1-keep,
#   kind=ast,
# ]
async def _handle_generate_markdown_file(data: dict[str, Any], websocket) -> None:
    """Handle F12-driven request to generate/regenerate Markdown on disk from a subtree.

    THIN LAUNCHER (May 2026 redesign):
        Performs pre-flight cache quiescence, then launches a detached
        weave_worker.py subprocess in `markdown_generate` mode. Returns
        immediately with a job_id; the actual 8-phase pipeline runs in
        the worker process and reports progress via cartographer_jobs/
        JSON files (which the GLIMPSE widget polls).

        Why this design: see Workflowy doc node
            "4 CARTO BACKGROUND WORKERS & CACHE QUIESCENCE"
        Specifically the section " History: why F12+3 was originally broken".

        The previous implementation ran the entire 8-phase pipeline inline
        in the MCP server's WebSocket event loop, which blocked all other
        MCP traffic (chat tool calls, F9, etc.) for 5-10 minutes per F12+3
        invocation and triggered "MCP server returned no results" errors
        in TypingMind after 60s.

    Pre-flight quiescence (kept inline):
        Even though the actual pipeline now runs in a detached worker, the
        handler still does pre-flight cache quiescence here. Reasons:
          1. Ensures the on-disk /nodes-export snapshot is fresh before the
             worker spawns and warm-starts from it.
          2. Provides a single ordering point: F12+3 won't START while another
             CARTO worker is mid-mutation on a possibly-overlapping subtree.
             (User-discipline still required to avoid conflicts.)
        Cost: at most one rate-limited /nodes-export refresh (~30-60s, often
        coalesced to near-zero if cache is already warm).
    """
    node_id = data.get("node_id")
    if not node_id:
        return

    try:
        # Pre-flight: ensure cache is fresh and no overlapping CARTO workers
        # are mid-mutation. After this returns, it's safe to spawn the worker.
        await _handler_preflight_cache_quiescence(
            reason=f"generate_markdown_file preflight for {node_id}",
            source="f12_generate_markdown_file",
        )

        # ZOOM-SAFE FILE RESOLUTION (generic, applies to EVERY single-F12+3
        # dispatch path). The client may send the UUID of a descendant heading
        # rather than the Markdown FILE node -- e.g. when the user is ZOOMED IN
        # inside the file and the file root / Path: node is not in the DOM, so
        # the client cannot identify the enclosing file. We walk UP the
        # /nodes-export cache (zoom-proof) to the enclosing Markdown FILE node
        # and regenerate THAT. If the sent node is already a markdown FILE node
        # the resolver returns it unchanged. If resolution finds no enclosing
        # markdown file (e.g. inside a non-markdown file, or no file at all)
        # we fall back to the original node_id so the pipeline can fail with
        # its own actionable "missing Path:" error rather than silently doing
        # nothing. (This is the same cache-ancestor-walk trick F12+4 used.)
        target_uuid = str(node_id)
        try:
            resolved = _resolve_enclosing_markdown_file_via_cache(str(node_id))
            if resolved and resolved != target_uuid:
                log_event(
                    f"F12+3 zoom-resolve: node {node_id} -> enclosing markdown "
                    f"FILE node {resolved}",
                    "WS_HANDLER",
                )
                target_uuid = resolved
            elif resolved:
                target_uuid = resolved
        except Exception as e:  # noqa: BLE001
            log_event(
                f"F12+3 zoom-resolve failed for {node_id} ({e}); using node as-is",
                "WS_HANDLER",
            )

        # Launch detached worker subprocess. Returns immediately with job_id.
        async_result = await _start_carto_markdown_generate_job(root_uuid=target_uuid)

        log_event(
            f"F12+3 markdown generate launched for {node_id}: "
            f"job_id={async_result.get('job_id')!r}, success={async_result.get('success')}",
            "WS_HANDLER",
        )

        # Send WebSocket reply immediately. The widget will poll job JSON for progress.
        payload: dict[str, Any] = {
            "action": "generate_markdown_file_result",
            "node_id": node_id,
        }
        if isinstance(async_result, dict):
            payload.update(async_result)
        await websocket.send(json.dumps(payload))
        return
    except Exception as e:
        err_msg = f"_handle_generate_markdown_file launcher error for {node_id}: {e}"
        log_event(err_msg, "WS_HANDLER")
        try:
            await websocket.send(json.dumps({
                "action": "generate_markdown_file_result",
                "success": False,
                "node_id": node_id,
                "error": err_msg
            }))
        except Exception:
            pass
        return


# @beacon[
#   id=carto-rev-mat@_sanitize_markdown_filename,
#   slice_labels=f9-f12-handlers,nexus-md-header-path,nexus-path-resolution-logic,carto-rev-markdown-materialize,core-v1-keep,
#   kind=ast,
#   comment=Derive a safe .md filename from a Workflowy node name for F12+4 materialize. Strips leading decoration/emoji, trailing #tags, illegal filename chars; collapses whitespace to underscores; guarantees a non-empty stem and a .md extension.,
# ]
def _sanitize_markdown_filename(node_name: str | None) -> str:
    """Turn a Workflowy node name into a safe ``<stem>.md`` filename.

    - Strips a trailing run of #tags (and the trident decoration).
    - Strips characters illegal in Windows/POSIX filenames.
    - Collapses internal whitespace to single underscores.
    - Falls back to ``capture`` when nothing usable remains.
    """
    import re as _re

    s = str(node_name or "").strip()
    # Drop a trailing tag/trident region: tokens that are #tags or the trident.
    tokens = s.split()
    while tokens and (tokens[-1].startswith("#") or tokens[-1] == "\U0001F531"):
        tokens.pop()
    s = " ".join(tokens).strip()
    # Remove characters illegal in filenames on Windows + POSIX.
    s = _re.sub(r'[<>:"/\\|?*\x00-\x1f]', "", s)
    # Collapse whitespace runs to single underscores.
    s = _re.sub(r"\s+", "_", s).strip("._")
    if not s:
        s = "capture"
    # Cap length to keep paths sane.
    if len(s) > 120:
        s = s[:120].rstrip("._")
    return f"{s}.md"


# @beacon[
#   id=carto-rev-mat@_inject_leading_text_heading_if_needed,
#   slice_labels=f9-f12-handlers,nexus-md-header-path,nexus-path-resolution-logic,carto-rev-markdown-materialize,core-v1-keep,
#   kind=ast,
#   comment=F12+4 leading-text fix: if the note's body (after optional YAML frontmatter) starts with prose BEFORE the first Markdown heading, synthesize a leading '# Leading text' H1 above that prose so the pre-heading text is not lost when the note is split into a heading subtree. No-op when the body already opens with a heading or is empty.,
# ]
def _inject_leading_text_heading_if_needed(note_text: str) -> str:
    r"""Prepend a synthetic ``# Leading text`` H1 when a note opens with prose.

    F12+4 turns a node's Markdown note into a heading subtree (each heading
    becomes a child node). Any text that appears BEFORE the first heading has
    no heading to attach to, so it is silently lost during the split. To
    preserve it, when the note body (after any leading YAML frontmatter)
    begins with non-blank content that is NOT a Markdown heading, we inject a
    synthetic ``# Leading text`` heading directly above that content — as if
    the file had always opened with that heading. The leading prose then maps
    cleanly into a ``Leading text`` node.

    Behavior:
    - Optional YAML frontmatter (a leading ``---`` ... ``---`` block) is
      detected and preserved untouched ABOVE the injected heading.
    - If the first non-blank body line is already a heading
      (``^ {0,3}#{1,64}\s``), the note is returned unchanged.
    - If the body is empty/blank, returned unchanged (nothing to protect).
    - The heading level is H1 by design (the file's new top-level section).

    This runs for BOTH F12+4 regimes (persistent new-file and the
    markdown-inside-markdown temporary split): in both, pre-heading prose
    would otherwise be dropped, and a ``Leading text`` section is strictly
    better than silent loss.
    """
    import re as _re

    if not isinstance(note_text, str) or not note_text.strip():
        return note_text

    lines = note_text.splitlines()

    # 1) Detect + skip an optional leading YAML frontmatter block so the
    #    synthetic heading lands BELOW it (frontmatter must stay at the top).
    body_start = 0
    if lines and lines[0].strip() == "---":
        for i in range(1, len(lines)):
            if lines[i].strip() == "---":
                body_start = i + 1
                break
        # If no closing fence is found, treat the whole thing as body (no
        # valid frontmatter) and protect from the top.
        else:
            body_start = 0

    # 2) Find the first non-blank line in the body.
    first_content_idx = None
    for i in range(body_start, len(lines)):
        if lines[i].strip():
            first_content_idx = i
            break

    if first_content_idx is None:
        # Body is empty/blank (only frontmatter or whitespace). Nothing to do.
        return note_text

    # 3) If the first body content line is already a Markdown heading, the
    #    parser will anchor everything correctly; no injection needed.
    heading_re = _re.compile(r"^ {0,3}#{1,64}\s")
    if heading_re.match(lines[first_content_idx]):
        return note_text

    # 4) Inject '# Leading text' immediately above the first body content line,
    #    preserving any frontmatter (and any blank lines) above it.
    head = lines[:first_content_idx]
    tail = lines[first_content_idx:]
    injected = head + ["# Leading text", ""] + tail
    return "\n".join(injected)


# @beacon[
#   id=carto-rev-mat@_strip_leading_cartographer_metadata_block,
#   role=ƒ _strip_leading_cartographer_metadata_block(note_text),
#   slice_labels=f9-f12-handlers,nexus-md-header-path,carto-rev-markdown-materialize,core-v1-keep,
#   kind=ast,
#   comment=F12+4 hygiene: strip a LEADING Cartographer metadata block (MD_PATH: … --- or BEACON (…) … ---) from a node's note before materializing it to a .md. Needed because a Dump-Bay child that was already written back to the primary file via F12+3 carries such a block at the top of its note; without stripping it, that metadata would be written into the new .md as body content (and then split into bogus child nodes). Mirrors markdown_roundtrip._strip_md_path_block / _strip_md_ast_beacon_block but kept local to avoid importing module privates.,
# ]
def _strip_leading_cartographer_metadata_block(note_text: str) -> str:
    """Strip a leading ``MD_PATH:`` or ``BEACON (…)`` metadata block from a note.

    F12+4 can be run on a node BOTH before and after the enclosing capsule has
    been written back to the primary Markdown file via F12+3. After an F12+3,
    a Dump-Bay child node carries a leading Cartographer metadata block
    (``MD_PATH:`` … ``---`` or ``BEACON (MD AST)`` … ``---``) at the very top of
    its note. That block is metadata ABOUT the heading, not body content — so
    when we materialize the note into a new ``.md`` it must be removed first,
    or it would be written into the file as literal text and then split into
    spurious child nodes.

    Behavior: if the note's first non-blank line opens a recognized metadata
    block, remove everything through that block's closing ``---`` (and any
    blank lines immediately after it). Otherwise return the note unchanged.
    Only ONE leading block is stripped (there is never more than one).

    This mirrors ``markdown_roundtrip._strip_md_path_block`` /
    ``_strip_md_ast_beacon_block`` but is kept local to ``server.py`` so the
    handler does not import another module's private helpers.
    """
    if not isinstance(note_text, str) or not note_text.strip():
        return note_text

    lines = note_text.splitlines()
    # Find first non-blank line (the block, if any, must be at the very top
    # modulo leading blank lines).
    start = 0
    while start < len(lines) and not lines[start].strip():
        start += 1
    if start >= len(lines):
        return note_text

    first = lines[start].strip()
    opens_block = first == "MD_PATH:" or first.startswith("BEACON (")
    if not opens_block:
        return note_text

    # Scan to the block's closing '---'.
    end = start + 1
    while end < len(lines):
        if lines[end].strip() == "---":
            end += 1
            break
        end += 1
    # Consume trailing blank lines after the block.
    while end < len(lines) and not lines[end].strip():
        end += 1

    remaining = lines[:start] + lines[end:]
    # Drop any now-leading blank lines.
    while remaining and not remaining[0].strip():
        remaining.pop(0)
    return "\n".join(remaining)


# @beacon[
#   id=carto-rev-mat@_handle_materialize_markdown_file,
#   role=⚡ _handle_materialize_markdown_file(data, websocket),
#   slice_labels=f9-f12-handlers,nexus-md-header-path,ra-websocket,nexus-path-resolution-logic,carto-rev-markdown-materialize,ra-carto-jobs,core-v1-keep,
#   kind=ast,
# ]
async def _handle_materialize_markdown_file(data: dict[str, Any], websocket) -> None:
    """Handle F12+4: materialize a Workflowy node's NOTE into a NEW Markdown file.

    The user pastes/drops a Markdown blob into a Workflowy node's NOTE (the
    Level-0 / Dump-Bay ingestion pattern). F12+4 turns that note into a real,
    Cartographer-mapped Markdown FILE node, with NO need for the user to think
    about where on disk the file lives.

    Steps:
      1. Reject if the node has ANY children (server-side authoritative check
         against the /nodes-export cache; the extension also pre-checks the DOM
         for belt-and-suspenders). Empty subtree is REQUIRED so the auto-F12+1
         reconcile is a pure CREATE of mapped children from disk.
      2. Reject if the note is empty (nothing to materialize).
      3. Resolve the target on-disk DIRECTORY + the note Path: value form via
         resolve_new_markdown_dir_from_ancestors:
           - header-bearing ancestor (Root:/folder) -> relative ``Path: file.md``
           - else the extension default_markdown_folder -> absolute ``Path: <abs>``
         Enforce the directory EXISTS on disk (fail closed with a clear error).
      4. Derive a collision-safe ``<stem>.md`` filename from the node name.
      5. Write the note text VERBATIM to the .md (whatever heading levels it
         has; F12+1 handles non-H1 starts / skips just fine).
      6. Replace the node's NOTE with the FILE-node ``Path:`` header.
      7. Launch a detached CARTO_REFRESH (F12+1) job on this node so its
         children are created from disk. Async; the widget shows the same
         status as a normal F12+1. The job's completion triggers the single
         post-op /nodes-export cache refresh via the existing CARTO watcher.

    Cache policy (Dan-approved): we SKIP the expensive pre-flight /nodes-export
    refresh (the note text arrives live in the payload, and the empty-children
    check tolerates a slightly-stale snapshot for a node the user just created),
    but KEEP the normal post-F12+1 refresh so the new children become visible.
    """
    import os as _os

    node_id = data.get("node_id") or data.get("target_uuid") or data.get("uuid")
    node_name = data.get("node_name") or ""
    node_note = data.get("node_note")
    default_folder = data.get("default_markdown_folder") or ""
    # F12+4 SAVE option (Dan, 2026): in the markdown-inside-markdown (temporary)
    # regime, the extension's second-stage popup lets the user choose to KEEP
    # the generated subset .md (a permanent backing file) instead of deleting
    # it. The flag is only meaningful when is_temporary is True (resolved
    # below); it is ignored in the persistent new-file regime.
    keep_generated_file = bool(data.get("keep_generated_file"))

    def _fail(msg: str) -> None:
        log_event(f"_handle_materialize_markdown_file: {msg}", "WS_HANDLER")

    if not node_id:
        await websocket.send(json.dumps({
            "action": "materialize_markdown_file_result",
            "success": False,
            "error": "No node_id provided in materialize_markdown_file payload",
        }))
        return

    client = get_client()

    # Use the EXISTING cache snapshot (no forced pre-flight refresh, by design).
    try:
        all_nodes = client._get_nodes_export_cache_nodes()
    except Exception as e:  # noqa: BLE001
        all_nodes = []
        _fail(f"nodes-export cache unavailable ({e}); proceeding with payload-only checks")
    nodes_by_id: dict[str, dict[str, Any]] = {
        str(n.get("id")): n for n in all_nodes if n.get("id")
    }

    # Overlay LIVE ancestor notes from the payload onto the cached node dicts.
    # F12+4 skips the (rate-limited) pre-flight cache refresh, so the cache may
    # not yet reflect the user's just-typed FILEBASE:/folder notes on ancestors.
    # The extension sends the live DOM ancestor chain ([{id, note}, ...]); we
    # patch those notes into nodes_by_id so the FILEBASE + directory ancestor
    # walks below read fresh data. If an ancestor isn't in the cache at all, we
    # synthesize a minimal node so the walkers can still see its note (parent
    # links come from the cache where present; the payload is leaf-first).
    payload_ancestors = data.get("ancestors") if isinstance(data, dict) else None
    if isinstance(payload_ancestors, list):
        prev_id: str | None = None
        for entry in payload_ancestors:
            if not isinstance(entry, dict):
                continue
            aid = entry.get("id")
            if not aid:
                continue
            aid = str(aid)
            anote = str(entry.get("note") or "")
            existing = nodes_by_id.get(aid)
            if existing is not None:
                existing["note"] = anote
                if "no" in existing:
                    existing["no"] = anote
            else:
                # Not in cache: synthesize a minimal node. Link the PREVIOUS
                # (nearer-leaf) payload ancestor's parent to this one so the
                # parent_id walk can still traverse the synthesized chain.
                nodes_by_id[aid] = {"id": aid, "note": anote}
            # Stitch parent_id for the chain in leaf-first order: the previously
            # seen (nearer) node's parent is THIS node. Only set when missing so
            # we never clobber a real cached parent link.
            if prev_id is not None:
                prev = nodes_by_id.get(prev_id)
                if prev is not None and not (prev.get("parent_id") or prev.get("parentId")):
                    prev["parent_id"] = aid
            prev_id = aid
        # Stitch the TARGET node's parent to the nearest payload ancestor when
        # the cache lacks it (e.g. the target node itself is freshly created).
        if payload_ancestors:
            first_anc = payload_ancestors[0]
            if isinstance(first_anc, dict) and first_anc.get("id"):
                tgt = nodes_by_id.get(str(node_id))
                if tgt is None:
                    nodes_by_id[str(node_id)] = {
                        "id": str(node_id),
                        "parent_id": str(first_anc["id"]),
                    }
                elif not (tgt.get("parent_id") or tgt.get("parentId")):
                    tgt["parent_id"] = str(first_anc["id"])

    # 1) Belt-and-suspenders authoritative no-children check against the cache.
    # (The extension already refuses to offer F12+4 when the DOM shows any
    # visible OR collapsed children; this is the server-side backstop.)
    has_children = any(
        (str(n.get("parent_id") or n.get("parentId") or "") == str(node_id))
        for n in all_nodes
    )
    if has_children:
        await websocket.send(json.dumps({
            "action": "materialize_markdown_file_result",
            "success": False,
            "node_id": node_id,
            "error": (
                "Refusing to materialize: node has children. F12+4 only works on a "
                "childless node (the note becomes the whole .md file). Move or remove "
                "the children first."
            ),
        }))
        return

    # 2) Resolve the note text. Prefer the live payload; fall back to cache.
    if node_note is None:
        node_for_note = nodes_by_id.get(str(node_id))
        node_note = str(node_for_note.get("note") or node_for_note.get("no") or "") if node_for_note else ""
    else:
        node_note = str(node_note)

    if not node_note.strip():
        await websocket.send(json.dumps({
            "action": "materialize_markdown_file_result",
            "success": False,
            "node_id": node_id,
            "error": "Refusing to materialize: the node's note is empty (nothing to write).",
        }))
        return

    # 3) Resolve target directory + note Path: value form.
    from .client.api_client_nexus import resolve_new_markdown_dir_from_ancestors

    try:
        target = resolve_new_markdown_dir_from_ancestors(
            node_id=str(node_id),
            nodes_by_id=nodes_by_id,
            default_folder=default_folder or None,
        )
    except Exception as e:  # noqa: BLE001
        await websocket.send(json.dumps({
            "action": "materialize_markdown_file_result",
            "success": False,
            "node_id": node_id,
            "error": str(e),
        }))
        return

    target_dir = target.get("target_dir")
    path_value_is_relative = bool(target.get("path_value_is_relative"))
    # TEMPORARY regime (Dan, 2026): the target node lives inside a mapped
    # Markdown FILE node, so the .md we write is a THROWAWAY vehicle. In this
    # mode we do NOT rewrite the node's note to a Path: header; instead we CLEAR
    # the note to "" (the raw blob has been written to the temp .md and is about
    # to be split into this node's children, so keeping it would duplicate
    # content and corrupt the next F12+3). We pass the written path to F12+1 as
    # source_path_override, and ask the worker to delete the temp .md once the
    # reconcile completes. The next F12+3 on the enclosing file rebuilds the
    # node's proper AST/beacon metadata.
    is_temporary = bool(target.get("is_temporary"))

    if not target_dir or not _os.path.isdir(target_dir):
        await websocket.send(json.dumps({
            "action": "materialize_markdown_file_result",
            "success": False,
            "node_id": node_id,
            "error": (
                f"Resolved target directory does not exist on disk: {target_dir!r}. "
                "Create it, fix the ancestor Root:/Path:, or set a valid "
                "default_markdown_folder in the extension options."
            ),
        }))
        return

    # 4) Collision-safe filename.
    # Base stem = sanitized current-node name. If an ANCESTOR carries a
    # FILEBASE: in its note metadata block, prefix the stem with it:
    #   "<filebase> - <node-name>.md"
    # (nearest-ancestor FILEBASE wins; intermediate nodes are skipped). The
    # FILEBASE value is already right-stripped of trailing tags/emoji by the
    # client helper; we still run the whole stem through the filename sanitizer
    # so illegal characters / whitespace are normalized consistently.
    from .client.api_client_nexus import find_filebase_from_ancestors

    node_stem = _os.path.splitext(_sanitize_markdown_filename(node_name))[0]
    filebase = None
    try:
        filebase = find_filebase_from_ancestors(
            node_id=str(node_id),
            nodes_by_id=nodes_by_id,
        )
    except Exception as e:  # noqa: BLE001
        _fail(f"FILEBASE lookup failed ({e}); using bare node name")
        filebase = None

    if filebase:
        filebase_stem = _os.path.splitext(_sanitize_markdown_filename(filebase))[0]
        combined = f"{filebase_stem} - {node_stem}"
        filename = _sanitize_markdown_filename(combined)
    else:
        filename = f"{node_stem}.md"

    stem, ext = _os.path.splitext(filename)
    abs_path = _os.path.join(target_dir, filename)
    n = 2
    while _os.path.exists(abs_path):
        filename = f"{stem}_{n}{ext}"
        abs_path = _os.path.join(target_dir, filename)
        n += 1

    # 5) Write the note text to disk.
    # METADATA-STRIP (Dan, 2026): F12+4 may run on a node that was already
    # written back to the primary Markdown file via F12+3 (the common
    # Dump-Bay-child case once a capsule has been persisted). Such a node
    # carries a LEADING Cartographer metadata block (MD_PATH: … --- or
    # BEACON (…) … ---) at the top of its note. That is metadata ABOUT the
    # heading, not body content, so strip it before materializing — otherwise
    # it would be written into the new .md as literal text and split into
    # spurious child nodes. No-op when the note has no leading metadata block
    # (the not-yet-persisted case). This makes F12+4 work identically before
    # and after the node has been mapped back to the primary file.
    materialize_note = _strip_leading_cartographer_metadata_block(node_note)
    if not materialize_note.strip():
        await websocket.send(json.dumps({
            "action": "materialize_markdown_file_result",
            "success": False,
            "node_id": node_id,
            "error": (
                "Refusing to materialize: after stripping the node's leading "
                "Cartographer metadata block, no body content remains to write."
            ),
        }))
        return
    # LEADING-TEXT FIX (Dan, 2026): if the note opens with prose BEFORE the
    # first heading (after any YAML frontmatter), synthesize a '# Leading text'
    # H1 above it so that pre-heading prose is NOT lost when the note is split
    # into a heading subtree. No-op when the body already starts with a heading.
    # Applies to both regimes (persistent new file + temporary md-in-md split).
    note_to_write = _inject_leading_text_heading_if_needed(materialize_note)
    try:
        with open(abs_path, "w", encoding="utf-8") as f:
            f.write(note_to_write)
            if not note_to_write.endswith("\n"):
                f.write("\n")
    except Exception as e:  # noqa: BLE001
        await websocket.send(json.dumps({
            "action": "materialize_markdown_file_result",
            "success": False,
            "node_id": node_id,
            "error": f"Failed to write Markdown file {abs_path!r}: {e}",
        }))
        return

    # 6) Replace the node's NOTE with the FILE-node Path: header. The header
    # value is RELATIVE (bare filename) when an ancestor Root:/folder supplies
    # the rest of the path, else ABSOLUTE when we used the default folder.
    #
    # TEMPORARY regime: SKIP this entirely. The node must NOT become a mapped
    # FILE node (it lives inside an already-mapped Markdown file). We leave its
    # note untouched and instead drive F12+1 via source_path_override below.
    if is_temporary:
        # Markdown-inside-markdown: the .md we wrote lives in the default folder
        # and is NOT a portable descendant of the enclosing mapped file. Two
        # sub-regimes, chosen by the extension's second-stage Save/Delete popup:
        #
        #   DELETE (keep_generated_file=False, the historical default): the .md
        #     is a THROWAWAY split-vehicle. Clear the node's note to "" and ask
        #     the F12+1 worker to delete the temp .md after the reconcile.
        #
        #   SAVE (keep_generated_file=True): KEEP the .md as a permanent subset
        #     backing file. Set the node's note to a DUMMY MD_PATH: metadata
        #     block whose body carries the ABSOLUTE Path: to the saved .md (see
        #     _extract_dummy_path_from_metadata_block on the read side). The
        #     dummy block is silently STRIPPED by F12+3 on the primary file (so
        #     the Path: line is NEVER written to the primary .md) yet readable
        #     by a DIRECT F12+1 on THIS node (which re-splits the saved subset
        #     .md into children). Either way the node is NOT a mapped FILE node
        #     of the enclosing tree; the next F12+3 rebuilds correct metadata.
        if keep_generated_file:
            from .client.api_client_nexus import _F12P4_DUMMY_BLOCK_COMMENT
            new_note = (
                "MD_PATH:\n"
                f"Path: {abs_path}\n"
                f"{_F12P4_DUMMY_BLOCK_COMMENT}\n"
                "---"
            )
            try:
                await client.update_node(
                    node_id=str(node_id),
                    request=NodeUpdateRequest(note=new_note),
                )
            except Exception as e:  # noqa: BLE001
                _fail(
                    f"failed to set dummy MD_PATH: block on saved-regime node {node_id}: {e}; "
                    "the subtree split will still proceed but the node will lack the "
                    "saved-file Path: pointer (a direct re-F12+1 on this node won't work "
                    "until the note is fixed; an F12+3 on the primary file is unaffected)"
                )
            async_result = await _start_carto_refresh_job(
                root_uuid=str(node_id),
                mode="file",
                extra_job_fields={
                    "source_path_override": abs_path,
                    "delete_temp_file_after": False,
                },
            )
            payload: dict[str, Any] = {
                "action": "materialize_markdown_file_result",
                "success": True,
                "node_id": node_id,
                "file_path": abs_path,
                "path_value": abs_path,
                "path_value_is_relative": False,
                "resolve_source": target.get("source"),
                "is_temporary": True,
                "saved_generated_file": True,
                "filebase": filebase,
            }
            if isinstance(async_result, dict):
                for k in ("job_id", "pid", "detached", "mode", "log_file", "job_file"):
                    if k in async_result:
                        payload[k] = async_result[k]
                if not async_result.get("success", True):
                    payload["refresh_launch_error"] = async_result.get("error")
            log_event(
                f"F12+4 materialized note -> SAVED {abs_path} (markdown-inside-markdown, "
                f"keep_generated_file=True; node note set to dummy MD_PATH: block with "
                f"absolute Path:; temp .md RETAINED); launched F12+1 "
                f"job_id={async_result.get('job_id') if isinstance(async_result, dict) else None}",
                "WS_HANDLER",
            )
            await websocket.send(json.dumps(payload))
            return

        path_value = None
        new_note = ""
        # 6-temp) EMPTY the node's note. The node lives inside an already-mapped
        # Markdown file, so it must NOT become a mapped FILE node (no Path:
        # header) AND it must NOT keep the raw Markdown blob — the blob has been
        # written to the throwaway .md and is about to be split into this node's
        # children, so leaving it in the note would duplicate the content AND
        # corrupt the next F12+3 (which would read the leftover note as body
        # text for this heading). We clear it to "" so the node becomes a clean
        # structural parent of the freshly-split subtree; the next F12+3 on the
        # enclosing file then rebuilds proper AST/beacon metadata.
        #
        # SAFETY / ORDERING: this is race-free even though the F12+1 worker is
        # async/detached. The worker reconciles using source_path_override and
        # builds CHILDREN under node_id; it never reads this node's own note
        # (unlike the persistent regime, which needs the Path: header). So
        # clearing the note here in the main process has no effect on the
        # worker's input. We do it BEFORE launching the job purely for
        # determinism.
        try:
            await client.update_node(
                node_id=str(node_id),
                request=NodeUpdateRequest(note=""),
            )
        except Exception as e:  # noqa: BLE001
            # Non-fatal: the split still proceeds. Report it so the user knows
            # the leftover note needs a manual clear (or will be cleaned by the
            # next F12+3).
            _fail(
                f"failed to clear note on temporary-regime node {node_id}: {e}; "
                "the subtree split will still proceed but the stale note remains"
            )
        # 7) Auto-trigger F12+1 with the throwaway path as an explicit override
        # and ask the worker to delete the temp .md after the reconcile.
        async_result = await _start_carto_refresh_job(
            root_uuid=str(node_id),
            mode="file",
            extra_job_fields={
                "source_path_override": abs_path,
                "delete_temp_file_after": True,
            },
        )
        payload: dict[str, Any] = {
            "action": "materialize_markdown_file_result",
            "success": True,
            "node_id": node_id,
            "file_path": abs_path,
            "path_value": None,
            "path_value_is_relative": False,
            "resolve_source": target.get("source"),
            "is_temporary": True,
            "filebase": filebase,
        }
        if isinstance(async_result, dict):
            for k in ("job_id", "pid", "detached", "mode", "log_file", "job_file"):
                if k in async_result:
                    payload[k] = async_result[k]
            if not async_result.get("success", True):
                payload["refresh_launch_error"] = async_result.get("error")
        log_event(
            f"F12+4 materialized note -> TEMP {abs_path} (markdown-inside-markdown; "
            f"node note CLEARED; temp .md will be deleted after reconcile); launched "
            f"F12+1 job_id={async_result.get('job_id') if isinstance(async_result, dict) else None}",
            "WS_HANDLER",
        )
        await websocket.send(json.dumps(payload))
        return

    path_value = filename if path_value_is_relative else abs_path
    new_note = f"Path: {path_value}"
    try:
        await client.update_node(
            node_id=str(node_id),
            request=NodeUpdateRequest(note=new_note),
        )
    except Exception as e:  # noqa: BLE001
        # The file is already written; report partial success so the user can
        # recover (e.g. set the note manually or retry F12+1).
        await websocket.send(json.dumps({
            "action": "materialize_markdown_file_result",
            "success": False,
            "node_id": node_id,
            "file_path": abs_path,
            "error": (
                f"Wrote {abs_path!r} but failed to update the node's note to the "
                f"FILE header: {e}. Set the note to 'Path: {path_value}' manually "
                "and run F12+1."
            ),
        }))
        return

    # Make the new FILE header visible to the DETACHED F12+1 worker (a fresh
    # process that warm-starts from the on-disk /nodes-export snapshot) WITHOUT
    # a rate-limited /nodes-export API refresh. We use the MERGE-SAFE on-disk
    # snapshot patcher: under a cross-process lock it RELOADS the newest
    # snapshot fresh (so a concurrent full refresh from another tab/process is
    # preserved, not clobbered by this process's older in-memory copy), patches
    # just this node's note to the new 'Path:' header, writes a new timestamped
    # snapshot atomically, and adopts it as our in-memory cache. Without this
    # the worker reads the stale (pre-materialize) note and fails with
    # "note is missing 'Path:'/'Root:' line".
    try:
        patch_result = await client.patch_nodes_export_snapshot_on_disk(
            [{"id": str(node_id), "note": new_note}]
        )
        if not (isinstance(patch_result, dict) and patch_result.get("success")):
            _fail(
                f"snapshot patch returned non-success: {patch_result!r}; "
                "detached F12+1 may read a stale note (file + Workflowy note are correct)"
            )
        elif patch_result.get("missing_ids"):
            _fail(
                f"snapshot patch could not find node {node_id} in the latest snapshot "
                f"(missing_ids={patch_result.get('missing_ids')}); detached F12+1 may read a "
                "stale note (file + Workflowy note are correct)"
            )
    except Exception as e:  # noqa: BLE001
        _fail(f"snapshot patch failed ({e}); detached F12+1 may read a stale note")
    # Also mark dirty as a backstop for any in-process follow-up.
    try:
        client._mark_nodes_export_dirty([str(node_id)])
    except Exception:  # noqa: BLE001
        pass

    # 7) Auto-trigger F12+1 (detached CARTO_REFRESH, mode=file). This creates
    # the mapped child nodes from the just-written .md. Async; widget shows the
    # same status as a normal F12+1; the CARTO watcher fires the single
    # post-op /nodes-export cache refresh on completion.
    async_result = await _start_carto_refresh_job(root_uuid=str(node_id), mode="file")

    payload: dict[str, Any] = {
        "action": "materialize_markdown_file_result",
        "success": True,
        "node_id": node_id,
        "file_path": abs_path,
        "path_value": path_value,
        "path_value_is_relative": path_value_is_relative,
        "resolve_source": target.get("source"),
        "filebase": filebase,
    }
    if isinstance(async_result, dict):
        # Carry job_id / pid / log_file etc. so the widget can track the refresh.
        for k in ("job_id", "pid", "detached", "mode", "log_file", "job_file"):
            if k in async_result:
                payload[k] = async_result[k]
        if not async_result.get("success", True):
            payload["refresh_launch_error"] = async_result.get("error")
    log_event(
        f"F12+4 materialized note -> {abs_path} (path_value={path_value!r}, "
        f"source={target.get('source')}); launched F12+1 job_id={async_result.get('job_id') if isinstance(async_result, dict) else None}",
        "WS_HANDLER",
    )
    await websocket.send(json.dumps(payload))


# @beacon[
#   id=carto-rev-mat@_node_is_path_or_file_header，,
#   role=_node_is_path_or_file_header(note_str: str),
#   slice_labels=f9-f12-handlers,nexus-md-header-path,nexus-path-resolution-logic,carto-rev-markdown-materialize,core-v1-keep,nexus--note-sessions,
#   kind=ast,
#   comment=Bulk F12+4 helper: classify a node's note as a Cartographer FILE/FOLDER header. Returns ('Root'|'Path', value) or None using the strict first-line-only _extract_path_header_from_note. A folder/path node has a header whose value has no recognized file extension; a file node's value has one (e.g. .md/.py).,
# ]
def _node_is_path_or_file_header(note_str: str) -> tuple[str, str] | None:
    """Return (kind, value) when this note carries a Cartographer Path:/Root: header.

    Thin wrapper over the canonical first-line-only classifier
    ``_extract_path_header_from_note`` (imported from api_client_nexus). Returns
    ``None`` for any note that is not a FILE/FOLDER header (plain nodes,
    markdown-heading nodes whose note opens with ``MD_PATH:``/``BEACON (``,
    source AST nodes, etc.).
    """
    try:
        from .client.api_client_nexus import _extract_path_header_from_note
    except Exception:  # noqa: BLE001
        return None
    return _extract_path_header_from_note(str(note_str or ""))


# @beacon[
#   id=carto-rev-mat@_path_value_looks_like_markdown_file，,
#   role=_path_value_looks_like_markdown_file(value: str),
#   slice_labels=f9-f12-handlers,nexus-md-header-path,nexus-path-resolution-logic,carto-rev-markdown-materialize,core-v1-keep,nexus--note-sessions,
#   kind=ast,
#   comment=Bulk F12+4 helper: does a Cartographer Path: value name a Markdown file (.md/.markdown)? Used by the bulk walk + eligibility classifier to decide whether to recurse INTO a file node (markdown -> yes; any other extension -> skip+prune).,
# ]
def _path_value_looks_like_markdown_file(value: str) -> bool:
    """Return True iff ``value`` (a Path: header value) names a Markdown file."""
    v = str(value or "").strip().lower()
    return v.endswith(".md") or v.endswith(".markdown")


# @beacon[
#   id=carto-rev-mat@_path_value_looks_like_any_file，,
#   role=_path_value_looks_like_any_file(value: str),
#   slice_labels=f9-f12-handlers,nexus-md-header-path,nexus-path-resolution-logic,carto-rev-markdown-materialize,core-v1-keep,nexus--note-sessions,
#   kind=ast,
#   comment=Bulk F12+4 helper: does a Cartographer Path: value name a FILE (has a filename extension) rather than a FOLDER segment? A folder node's Path: is a bare segment (no dot-extension); a file node's Path: ends in an extension. Used to distinguish path/folder nodes (recurse through) from file nodes (skip unless .md). Thin wrapper: the canonical implementation now lives in api_client_nexus (single source of truth, co-located with _extract_path_header_from_note + _classify_node_map_state); imported here via a function-scoped local import to avoid the api_client_nexus->server cycle, mirroring the other unguarded server->client local imports. NO inline fallback copy on purpose: a bool predicate has no safe 'unknown' value (returning False would mislabel a real file node as a folder and misroute the F12 menus), and if api_client_nexus is unimportable the whole server is non-functional anyway -- so we let the import raise loudly rather than keep a divergent second copy of the logic.,
# ]
def _path_value_looks_like_any_file(value: str) -> bool:
    """Return True iff ``value`` (a Path: header value) names a file (has an extension).

    A FOLDER node carries a bare path segment (e.g. ``client`` or
    ``src/workflowy_mcp``) with no filename extension; a FILE node's value ends
    in a recognized extension (``.md``, ``.py``, ``.js`` ...). We treat any
    trailing ``.<ext>`` on the basename as a file marker. ``Root:`` values are
    always directories (handled by the caller passing kind), so this is only
    consulted for ``Path:`` values.

    Canonical implementation moved to ``api_client_nexus`` (June 2026) so the
    new ``_classify_node_map_state`` and the note-session tools can share one
    source of truth without an upward import. This wrapper preserves every
    existing ``server.py`` call site byte-for-byte. There is deliberately NO
    inline fallback: see the beacon comment -- a bool predicate cannot fail
    safe, and an unimportable api_client_nexus is a dead server regardless, so
    we let the import raise rather than keep a divergent copy of the logic.
    """
    from .client.api_client_nexus import _path_value_looks_like_any_file as _impl
    return _impl(value)


# @beacon[
#   id=carto-rev-mat@_classify_bulk_materialize_eligibility，,
#   role=_classify_bulk_materialize_eligibility(),
#   slice_labels=f9-f12-handlers,nexus-md-header-path,ra-websocket,nexus-path-resolution-logic,carto-rev-markdown-materialize,core-v1-keep,nexus--note-sessions,
#   kind=ast,
#   comment=FIRST server-queried F12 menu-visibility check. Walks UP the nodes-export cache ancestor chain (zoom-proof, unlike the DOM) to classify the hovered node, then combines that with the client-reported visible/hidden child booleans to decide whether the F12+4 entry appears and which bulk sub-options enable. Returns {show, mode, visible_option_enabled, all_option_enabled, reason, classification}.,
# ]
def _classify_bulk_materialize_eligibility(
    *,
    node_id: str,
    has_visible_children: bool,
    has_hidden_children: bool,
) -> dict[str, Any]:
    """Decide whether the F12+4 entry appears for ``node_id`` and how.

    This is the authoritative, cache-backed eligibility classifier for the
    bulk-F12+4 feature. It is the FIRST menu-visibility decision in the system
    that round-trips to the server; every other F12 menu item is still decided
    client-side. We must do the ancestor walk on the SERVER (against the
    /nodes-export cache) because when the user is ZOOMED IN in Workflowy the
    DOM does not contain the ancestors above the zoom root, so the client
    cannot reliably tell whether the hovered node lives inside (say) a mapped
    Python file. The cache always has the full parent chain regardless of zoom.

    Inputs:
      node_id: hovered node UUID.
      has_visible_children / has_hidden_children: booleans the CLIENT computes
        from the DOM (the server cannot know visible-vs-hidden expansion
        state). Used only to enable/disable the two bulk sub-options.

    Returns a verdict dict:
      {
        show: bool,                  # does the F12+4 entry appear at all
        mode: 'single_leaf'|'bulk'|'none',
        visible_option_enabled: bool,  # enable "recurse VISIBLE only"
        all_option_enabled: bool,      # enable "recurse ALL incl. hidden"
        reason: str,                   # human-readable diagnostic
        classification: str,           # what the node was classified as
      }

    Decision tree (see the long design discussion):
      1. Node is inside a mapped NON-markdown file (or IS a non-md file node)
         -> show=false.
      2. Node IS a markdown (.md) file node -> show=true, bulk.
      3. Node is a folder/path node, a plain unmapped node, OR a node inside a
         mapped .md file -> show=true, bulk.
      (The single_leaf case -- childless + note-parses-as-markdown -- is left
       to the existing client-side path; the client only calls this endpoint
       when it needs the bulk verdict, i.e. for nodes WITH children or
       file/folder nodes. The server still returns mode='single_leaf' if it
       detects a childless markdown-content leaf, so the client can fall back
       cleanly.)
    """
    def _verdict(
        show: bool,
        mode: str,
        reason: str,
        classification: str,
    ) -> dict[str, Any]:
        # In the bulk case: "visible only" is enabled iff there are visible
        # children; "all incl. hidden" is always enabled.
        return {
            "show": show,
            "mode": mode,
            "visible_option_enabled": bool(show and mode == "bulk" and has_visible_children),
            "all_option_enabled": bool(show and mode == "bulk"),
            "reason": reason,
            "classification": classification,
        }

    client = get_client()
    try:
        all_nodes = client._get_nodes_export_cache_nodes()
    except Exception as e:  # noqa: BLE001
        return _verdict(False, "none", f"nodes-export cache unavailable ({e})", "error")
    nodes_by_id: dict[str, dict[str, Any]] = {
        str(n.get("id")): n for n in all_nodes if n.get("id")
    }

    node = nodes_by_id.get(str(node_id))
    if node is None:
        # Not in cache (e.g. freshly created and not yet refreshed). We cannot
        # walk ancestors; be permissive but conservative -- offer bulk only if
        # the client says there are children (otherwise the single-leaf client
        # path handles it).
        if has_visible_children or has_hidden_children:
            return _verdict(True, "bulk", "node not in cache; permissive bulk", "uncached")
        return _verdict(False, "none", "node not in cache and childless", "uncached")

    own_note = str(node.get("note") or node.get("no") or "")

    # (A) Is the hovered node ITSELF a Cartographer FILE/FOLDER header node?
    own_header = _node_is_path_or_file_header(own_note)
    if own_header is not None:
        kind, value = own_header
        if kind == "Root":
            # Root (repo folder) node -> always a folder; bulk applies.
            return _verdict(True, "bulk", "hovered node is a Root: folder node", "folder_root")
        # kind == 'Path'
        if _path_value_looks_like_any_file(value):
            # FILE node.
            if _path_value_looks_like_markdown_file(value):
                return _verdict(True, "bulk", "hovered node is a .md FILE node", "markdown_file")
            return _verdict(False, "none", "hovered node is a non-markdown FILE node", "nonmd_file")
        # Bare segment -> FOLDER node.
        return _verdict(True, "bulk", "hovered node is a Path: folder node", "folder_path")

    # (B) Walk UP the ancestor chain to find the nearest enclosing FILE node.
    # We classify based on whether that enclosing file is markdown or not.
    current_id = node.get("parent_id") or node.get("parentId")
    current_id = str(current_id) if current_id else None
    visited: set[str] = set()
    enclosing_file_is_markdown: bool | None = None
    while current_id and current_id not in visited:
        visited.add(current_id)
        anc = nodes_by_id.get(str(current_id))
        if not anc:
            break
        anc_note = str(anc.get("note") or anc.get("no") or "")
        hdr = _node_is_path_or_file_header(anc_note)
        if hdr is not None:
            ak, av = hdr
            if ak == "Path" and _path_value_looks_like_any_file(av):
                # Nearest enclosing FILE node found.
                enclosing_file_is_markdown = _path_value_looks_like_markdown_file(av)
                break
            # A Root: or folder Path: ancestor does NOT terminate the search
            # for an enclosing FILE -- a plain node can live directly under a
            # folder with no enclosing file. Keep walking up; but a folder
            # ancestor means "not inside a file" so we can stop and treat as
            # plain/folder context.
            if ak == "Root" or (ak == "Path" and not _path_value_looks_like_any_file(av)):
                # Reached a folder/root boundary with no intervening file node.
                enclosing_file_is_markdown = None
                break
        parent_id_val = anc.get("parent_id") or anc.get("parentId")
        current_id = str(parent_id_val) if parent_id_val else None

    if enclosing_file_is_markdown is False:
        # Inside a mapped NON-markdown file (e.g. a .py AST node). Never offer.
        return _verdict(False, "none", "node is inside a mapped non-markdown file", "inside_nonmd_file")

    # (C) Either inside a mapped .md file, or under a folder, or a plain
    # unmapped node. In all of these, the entry appears (bulk). A childless
    # such node will simply yield an empty explode set (harmless) -- and the
    # client typically routes the childless markdown-content case through its
    # existing single-leaf path, so this endpoint is mainly consulted for
    # nodes WITH children or file/folder nodes.
    classification = (
        "inside_markdown_file" if enclosing_file_is_markdown is True else "plain_or_folder"
    )
    return _verdict(True, "bulk", "node is bulk-eligible (folder/plain/in-md-file)", classification)


# @beacon[
#   id=carto-rev-mat@_handle_classify_bulk_materialize，
#   role=⚡ _handle_classify_bulk_materialize(data, websocket),
#   slice_labels=f9-f12-handlers,nexus-md-header-path,ra-websocket,nexus-path-resolution-logic,carto-rev-markdown-materialize,core-v1-keep,
#   kind=ast,
#   comment=WebSocket handler for the bulk-F12+4 eligibility query (action=classify_bulk_materialize). Reads node_id + has_visible_children/has_hidden_children from the payload, runs _classify_bulk_materialize_eligibility, and echoes the verdict back (with node_id for client-side correlation).,
# ]
async def _handle_classify_bulk_materialize(data: dict[str, Any], websocket) -> None:
    """Answer the client's F12+4 eligibility query for a hovered node."""
    node_id = data.get("node_id") or data.get("uuid") or data.get("target_uuid")
    if not node_id:
        await websocket.send(json.dumps({
            "action": "classify_bulk_materialize_result",
            "success": False,
            "error": "No node_id provided in classify_bulk_materialize payload",
        }))
        return
    has_visible_children = bool(data.get("has_visible_children"))
    has_hidden_children = bool(data.get("has_hidden_children"))
    verdict = _classify_bulk_materialize_eligibility(
        node_id=str(node_id),
        has_visible_children=has_visible_children,
        has_hidden_children=has_hidden_children,
    )
    await websocket.send(json.dumps({
        "action": "classify_bulk_materialize_result",
        "success": True,
        "node_id": node_id,
        **verdict,
    }))


# @beacon[
#   id=carto-rev-f12p3@_resolve_enclosing_markdown_file_via_cache,
#   role=_resolve_enclosing_markdown_file_via_cache(node_id: str),
#   slice_labels=f9-f12-handlers,nexus-md-header-path,ra-workflowy-cache,nexus-path-resolution-logic,carto-rev-markdown-full,core-v1-keep,nexus--note-sessions,
#   kind=ast,
#   comment=Zoom-proof resolver for F12+3: given ANY node_id, walk UP the /nodes-export cache ancestor chain (which never hides anything, unlike the zoomed-in DOM) to find the enclosing Markdown FILE node. If the node itself IS a markdown FILE node, returns it. Crucially IGNORES the md-in-md temp node's SECOND-line Path: (that node is never a reverse-Markdown target); the true primary file is the enclosing markdown FILE ancestor. Returns the FILE node's UUID, or None when no enclosing markdown file exists (e.g. inside a non-markdown file, or no file at all).,
# ]
def _resolve_enclosing_markdown_file_via_cache(node_id: str) -> str | None:
    """Resolve the enclosing Markdown FILE node UUID for ``node_id`` via cache.

    The DOM is unreliable here: when the user is ZOOMED IN inside a mapped
    Markdown file, the file root / Path: node is not in the DOM, so the client
    cannot send the correct FILE-node UUID for a single F12+3 triggered from a
    descendant heading. The /nodes-export cache always has the full parent
    chain regardless of zoom, so we resolve it server-side.

    Rules (mirrors the universal first-line-only header classifier):
      * If ``node_id`` itself is a markdown FILE node -> return it.
      * If it is a NON-markdown FILE node -> return None (F12+3 is md-only).
      * Otherwise walk UP via parent_id. The FIRST ancestor that is a FILE
        node (Path: header with a file extension on line 0) decides:
          - markdown -> return that ancestor's UUID.
          - non-markdown -> return None.
      * A md-in-md exploded temp node carries its Path: on the SECOND line of
        a leading MD_PATH: block, NOT line 0, so the first-line-only classifier
        correctly does NOT treat it as a FILE node -- we keep walking up to the
        real enclosing markdown file. (Confirmed: such a node is never itself
        the reverse-Markdown target.)
      * Reaching a Root:/folder boundary with no intervening file -> None.
      * Node not in cache / no enclosing file -> None.
    """
    client = get_client()
    try:
        all_nodes = client._get_nodes_export_cache_nodes()
    except Exception:  # noqa: BLE001
        return None
    nodes_by_id: dict[str, dict[str, Any]] = {
        str(n.get("id")): n for n in all_nodes if n.get("id")
    }

    node = nodes_by_id.get(str(node_id))
    if node is None:
        return None

    def _is_md_file_header(note_str: str) -> bool | None:
        """Return True (md file), False (non-md file), or None (not a file node)."""
        hdr = _node_is_path_or_file_header(note_str)
        if hdr is None:
            return None
        kind, value = hdr
        if kind != "Path" or not _path_value_looks_like_any_file(value):
            return None  # Root or folder Path -> not a file node.
        return _path_value_looks_like_markdown_file(value)

    # (A) Is the hovered node ITSELF a FILE node?
    own = _is_md_file_header(str(node.get("note") or node.get("no") or ""))
    if own is True:
        return str(node_id)
    if own is False:
        return None  # non-markdown file node

    # (B) Walk UP the ancestor chain to the nearest enclosing FILE node.
    current_id = node.get("parent_id") or node.get("parentId")
    current_id = str(current_id) if current_id else None
    visited: set[str] = set()
    while current_id and current_id not in visited:
        visited.add(current_id)
        anc = nodes_by_id.get(str(current_id))
        if not anc:
            return None
        anc_note = str(anc.get("note") or anc.get("no") or "")
        verdict = _is_md_file_header(anc_note)
        if verdict is True:
            return str(current_id)
        if verdict is False:
            return None  # enclosing file is non-markdown
        # Folder/Root: ancestor with no intervening file -> not inside a file.
        hdr = _node_is_path_or_file_header(anc_note)
        if hdr is not None:
            # It's a Root: or a folder Path: -> we've left the file scope.
            return None
        parent_id_val = anc.get("parent_id") or anc.get("parentId")
        current_id = str(parent_id_val) if parent_id_val else None
    return None


# @beacon[
#   id=carto-rev-f12p3@_classify_bulk_f12p3_eligibility,
#   role=_classify_bulk_f12p3_eligibility(),
#   slice_labels=f9-f12-handlers,nexus-md-header-path,ra-websocket,ra-workflowy-cache,nexus-path-resolution-logic,carto-rev-markdown-full,core-v1-keep,nexus--note-sessions,
#   kind=ast,
#   comment=Cache-backed (zoom-proof) eligibility classifier for the BULK F12+3 menu entry. Decision tree is SIMPLER than F12+4 (no submenu for availability, no child-visibility input needed to decide SHOW): a markdown FILE node -> single F12+3 (mode='single', no bulk entry); a node INSIDE a mapped file -> no bulk entry (degenerates to standard single F12+3 on the enclosing file, which the server resolves zoom-safely); any node that is NOT a file node and NOT inside a file (a folder/Root: node OR a plain unmapped Workflowy node) -> bulk. Returns {show, mode, reason, classification}.,
# ]
def _classify_bulk_f12p3_eligibility(*, node_id: str) -> dict[str, Any]:
    """Decide whether the BULK F12+3 entry appears for ``node_id``.

    Unlike the F12+4 bulk classifier, F12+3 needs NO child-visibility input to
    decide visibility (there is no availability submenu, and we never pre-scan
    descendants to decide -- per Dan). The verdict is purely a function of
    where the node sits relative to mapped files/folders in the cache.

    Returns:
      {
        show:  bool,                       # does the BULK F12+3 entry appear
        mode:  'bulk'|'single'|'none',     # 'single' => offer normal F12+3 only
        reason: str,
        classification: str,
      }

    Decision tree:
      1. Hovered node IS a markdown FILE node -> single (normal F12+3 entry;
         no bulk). mode='single'.
      2. Hovered node IS a non-markdown FILE node -> none (F12+3 is md-only).
      3. Hovered node is a Root:/folder node -> bulk.
      4. Hovered node is inside a mapped file (md or not) -> none for BULK;
         the standard single F12+3 path handles it (the server resolves the
         enclosing markdown file zoom-safely). mode='single' when the
         enclosing file is markdown, else 'none'.
      5. Hovered node is a plain unmapped node not inside any file -> bulk.
    """
    def _verdict(show: bool, mode: str, reason: str, classification: str) -> dict[str, Any]:
        return {"show": show, "mode": mode, "reason": reason, "classification": classification}

    client = get_client()
    try:
        all_nodes = client._get_nodes_export_cache_nodes()
    except Exception as e:  # noqa: BLE001
        return _verdict(False, "none", f"nodes-export cache unavailable ({e})", "error")
    nodes_by_id: dict[str, dict[str, Any]] = {
        str(n.get("id")): n for n in all_nodes if n.get("id")
    }

    node = nodes_by_id.get(str(node_id))
    if node is None:
        # Not in cache: be permissive -> offer bulk (an empty result is harmless).
        return _verdict(True, "bulk", "node not in cache; permissive bulk", "uncached")

    own_note = str(node.get("note") or node.get("no") or "")

    # (A) Hovered node is itself a FILE/FOLDER header?
    own_header = _node_is_path_or_file_header(own_note)
    if own_header is not None:
        kind, value = own_header
        if kind == "Root":
            return _verdict(True, "bulk", "hovered node is a Root: folder node", "folder_root")
        if _path_value_looks_like_any_file(value):
            if _path_value_looks_like_markdown_file(value):
                return _verdict(False, "single", "hovered node is a .md FILE node", "markdown_file")
            return _verdict(False, "none", "hovered node is a non-markdown FILE node", "nonmd_file")
        return _verdict(True, "bulk", "hovered node is a Path: folder node", "folder_path")

    # (B) Walk UP to the nearest enclosing FILE node.
    current_id = node.get("parent_id") or node.get("parentId")
    current_id = str(current_id) if current_id else None
    visited: set[str] = set()
    enclosing_file_is_markdown: bool | None = None
    hit_folder_boundary = False
    while current_id and current_id not in visited:
        visited.add(current_id)
        anc = nodes_by_id.get(str(current_id))
        if not anc:
            break
        anc_note = str(anc.get("note") or anc.get("no") or "")
        hdr = _node_is_path_or_file_header(anc_note)
        if hdr is not None:
            ak, av = hdr
            if ak == "Path" and _path_value_looks_like_any_file(av):
                enclosing_file_is_markdown = _path_value_looks_like_markdown_file(av)
                break
            # Root: or folder Path: -> folder boundary, no intervening file.
            hit_folder_boundary = True
            break
        parent_id_val = anc.get("parent_id") or anc.get("parentId")
        current_id = str(parent_id_val) if parent_id_val else None

    if enclosing_file_is_markdown is True:
        # Inside a markdown file -> standard single F12+3 handles it (zoom-safe).
        return _verdict(False, "single", "node is inside a mapped markdown file", "inside_markdown_file")
    if enclosing_file_is_markdown is False:
        return _verdict(False, "none", "node is inside a mapped non-markdown file", "inside_nonmd_file")

    # (C) Not inside any file: a folder descendant or a plain unmapped node.
    classification = "under_folder" if hit_folder_boundary else "plain_unmapped"
    return _verdict(True, "bulk", "node is bulk-eligible (folder/plain, not inside a file)", classification)


# @beacon[
#   id=carto-rev-f12p3@_handle_classify_bulk_f12p3,
#   role=⚡ _handle_classify_bulk_f12p3(data, websocket),
#   slice_labels=f9-f12-handlers,nexus-md-header-path,ra-websocket,nexus-path-resolution-logic,carto-rev-markdown-full,core-v1-keep,
#   kind=ast,
#   comment=WebSocket handler for the bulk-F12+3 eligibility query (action=classify_bulk_f12p3). Reads node_id, runs _classify_bulk_f12p3_eligibility, echoes the verdict {show,mode,reason,classification} back (with node_id for client-side correlation). No child-visibility input is needed (F12+3 bulk has no availability submenu).,
# ]
async def _handle_classify_bulk_f12p3(data: dict[str, Any], websocket) -> None:
    """Answer the client's BULK F12+3 eligibility query for a hovered node."""
    node_id = data.get("node_id") or data.get("uuid") or data.get("target_uuid")
    if not node_id:
        await websocket.send(json.dumps({
            "action": "classify_bulk_f12p3_result",
            "success": False,
            "error": "No node_id provided in classify_bulk_f12p3 payload",
        }))
        return
    verdict = _classify_bulk_f12p3_eligibility(node_id=str(node_id))
    await websocket.send(json.dumps({
        "action": "classify_bulk_f12p3_result",
        "success": True,
        "node_id": node_id,
        **verdict,
    }))


# @beacon[
#   id=carto-rev-f12p3@_collect_bulk_f12p3_markdown_file_nodes,
#   role=ƒ _collect_bulk_f12p3_markdown_file_nodes(root, child_getter, note_getter),
#   slice_labels=f9-f12-handlers,nexus-md-header-path,nexus-path-resolution-logic,carto-rev-markdown-full,core-v1-keep,
#   kind=ast,
#   comment=Bulk F12+3 collection walk (source-agnostic, mirrors _collect_bulk_materialize_leaves plumbing). DFS over a tree (client visible-DOM payload OR nodes-export cache subtree) gathering MARKDOWN FILE nodes only. Per-node rules: a markdown FILE node QUALIFIES and we do NOT descend into it (F12+3 regenerates the whole file from its Workflowy subtree); a non-markdown FILE node is skipped+pruned; folder/Root: nodes and plain nodes are recursed THROUGH. Uses the universal first-line-only header classifier, so a md-in-md temp node (Path on line 2) is never mistaken for a file node. Returns ordered list of {id,name} file-node descriptors.,
# ]
def _collect_bulk_f12p3_markdown_file_nodes(
    *,
    root: dict[str, Any],
    child_getter,
    note_getter,
) -> list[dict[str, Any]]:
    """Walk a tree and return the ordered set of Markdown FILE nodes.

    Source-agnostic, exactly like ``_collect_bulk_materialize_leaves``: ``root``
    is a node dict, ``child_getter(node)`` yields child node dicts, and
    ``note_getter(node)`` yields the note text. Serves BOTH execution modes
    (visible-only payload, all-incl-hidden cache subtree).

    Per-node rules (simpler than the F12+4 leaf walk -- we never descend into
    a file):
      * Markdown FILE node (Path: <name>.md/.markdown on line 0) -> QUALIFY;
        do NOT recurse into it (the whole file is regenerated from its
        Workflowy subtree by F12+3).
      * Non-markdown FILE node -> SKIP and do NOT recurse.
      * Folder (Root: or bare Path:) node -> recurse THROUGH, never qualify.
      * Plain (non-path, non-file) node -> recurse THROUGH, never qualify.

    Returns a list of ``{"id", "name"}`` dicts in document (pre-order) order.
    """
    files: list[dict[str, Any]] = []
    seen: set[str] = set()

    def _visit(node: dict[str, Any]) -> None:
        if not isinstance(node, dict):
            return
        nid = node.get("id") or node.get("uuid")
        if nid is not None:
            nid = str(nid)
            if nid in seen:
                return
            seen.add(nid)
        note = str(note_getter(node) or "")
        children = child_getter(node) or []

        header = _node_is_path_or_file_header(note)
        if header is not None:
            kind, value = header
            if kind == "Path" and _path_value_looks_like_any_file(value):
                # FILE node.
                if _path_value_looks_like_markdown_file(value) and nid is not None:
                    files.append({
                        "id": nid,
                        "name": str(node.get("name") or node.get("nm") or ""),
                    })
                # Either way (md or not), do NOT descend into a file node.
                return
            # Folder (Root: or bare Path:) -> recurse through, never qualify.
            for ch in children:
                _visit(ch)
            return

        # Plain (non-path, non-file) node -> recurse through.
        for ch in children:
            _visit(ch)

    _visit(root)
    return files


# @beacon[
#   id=carto-rev-f12p3@_handle_bulk_generate_markdown,
#   role=⚡ _handle_bulk_generate_markdown(data, websocket),
#   slice_labels=f9-f12-handlers,nexus-md-header-path,ra-websocket,nexus-path-resolution-logic,carto-rev-markdown-full,ra-carto-jobs,core-v1-keep,
#   kind=ast,
#   comment=Bulk F12+3 execution handler (action=bulk_generate_markdown). Builds the tree (walk_mode='visible' -> client visible_tree payload; 'all' -> cache subtree via _build_cache_subtree_for_bulk_materialize), runs _collect_bulk_f12p3_markdown_file_nodes to gather every Markdown FILE node, then fires ONE INDEPENDENT detached _start_carto_markdown_generate_job per file (N widget status lines, no parent coordinator -- per Dan). Each F12+3 job does its own pre-flight quiescence inside the pipeline; this handler does not block.,
# ]
async def _handle_bulk_generate_markdown(data: dict[str, Any], websocket) -> None:
    """Handle bulk F12+3: regenerate every Markdown FILE node under a node.

    Payload keys:
      node_id:      the targeted root UUID.
      walk_mode:    'visible' (use the client-sent visible_tree payload) or
                    'all' (server walks the cache subtree, incl. hidden).
      visible_tree: nested {root,children} payload (required for 'visible').
    """
    node_id = data.get("node_id") or data.get("uuid") or data.get("target_uuid")
    walk_mode = str(data.get("walk_mode") or "all").strip().lower()

    async def _fail(msg: str) -> None:
        await websocket.send(json.dumps({
            "action": "bulk_generate_markdown_result",
            "success": False,
            "node_id": node_id,
            "error": msg,
        }))

    if not node_id:
        await _fail("No node_id provided in bulk_generate_markdown payload")
        return

    # --- Build the tree to walk -------------------------------------------
    if walk_mode == "visible":
        vt = data.get("visible_tree")
        if not isinstance(vt, dict) or not vt.get("success", True):
            await _fail("walk_mode='visible' requires a successful visible_tree payload")
            return
        root_node = vt.get("root") if isinstance(vt.get("root"), dict) else None
        if root_node is None:
            await _fail("visible_tree payload missing root")
            return
        walk_root = {
            "id": root_node.get("id") or node_id,
            "name": root_node.get("name") or "",
            "note": root_node.get("note") or "",
            "children": vt.get("children") or [],
        }
    else:
        walk_root = await _build_cache_subtree_for_bulk_materialize(str(node_id))
        if walk_root is None:
            await _fail(f"node {node_id} not found in /nodes-export cache (cannot walk all-children)")
            return

    # --- Collect Markdown FILE nodes --------------------------------------
    md_files = _collect_bulk_f12p3_markdown_file_nodes(
        root=walk_root,
        child_getter=lambda n: n.get("children") or [],
        note_getter=lambda n: n.get("note") or n.get("no") or "",
    )
    if not md_files:
        await websocket.send(json.dumps({
            "action": "bulk_generate_markdown_result",
            "success": True,
            "node_id": node_id,
            "walk_mode": walk_mode,
            "file_count": 0,
            "launched": 0,
            "message": "No Markdown FILE nodes found under this node.",
        }))
        return

    # --- Fire one INDEPENDENT detached F12+3 job per Markdown file ----------
    launched = 0
    results: list[dict[str, Any]] = []
    errors: list[dict[str, Any]] = []
    for f in md_files:
        fid = str(f["id"])
        async_result = await _start_carto_markdown_generate_job(root_uuid=fid)
        entry = {"id": fid, "name": f.get("name")}
        if isinstance(async_result, dict):
            for k in ("job_id", "pid", "detached", "mode", "log_file", "job_file"):
                if k in async_result:
                    entry[k] = async_result[k]
            if async_result.get("success", True):
                launched += 1
            else:
                entry["launch_error"] = async_result.get("error")
                errors.append({"id": fid, "error": async_result.get("error")})
        results.append(entry)

    log_event(
        f"Bulk F12+3 on {node_id} (mode={walk_mode}): {len(md_files)} markdown files, "
        f"{launched} F12+3 jobs launched, {len(errors)} errors",
        "WS_HANDLER",
    )
    await websocket.send(json.dumps({
        "action": "bulk_generate_markdown_result",
        "success": True,
        "node_id": node_id,
        "walk_mode": walk_mode,
        "file_count": len(md_files),
        "launched": launched,
        "results": results,
        "errors": errors,
    }))


# @beacon[
#   id=carto-rev-md-modal@_handle_render_markdown_modal,
#   role=async _handle_render_markdown_modal(data, websocket),
#   slice_labels=f9-f12-handlers,nexus--md-preview,ra-websocket,nexus-path-resolution-logic,nexus--glimpse-extension,core-v1-keep,
#   kind=ast,
#   comment=WebSocket handler for the docked-modal SERVER render (action=render_markdown_modal). Direction-A request_id rail: composes the per-row Markdown STRING(s) on the server (mode 'snapshot' -> all rows; mode 'single' -> one focus_leaf row), using cache map-state/ancestry + markdown-it note detection. Echoes request_id. Never forces a /nodes-export refresh (detect+warn staleness).,
# ]
async def _handle_render_markdown_modal(data: dict[str, Any], websocket) -> None:
    """Compose the docked Markdown modal's view(s) server-side and reply.

    The browser sends its currently-VISIBLE tree (with live note bodies); we
    compose the Markdown STRING(s) using the canonical, zoom-proof Python
    composer and return them. The browser renders the returned string(s) to
    HTML with its existing marked + CSS pipeline (we never return HTML).

    Payload: request_id (client-minted correlation; echoed back so the broker
    routes the reply to ONLY the originating tab -- the first CLIENT-initiated
    request_id, riding the same generic rail GLIMPSE uses), root_uuid (info),
    visible_tree (nested {root,children} or nested root), mode ('snapshot' ->
    all rows; 'single' -> one focus_leaf row), focus_leaf (mode='single'), and
    optional max_chars (the modal forwards md_preview_max_chars).

    Reply 'render_markdown_modal_result' carries request_id, success, mode,
    and either 'renders' (snapshot) or 'markdown'+'truncated' (single), plus
    root_matched / cache_stale / stale_nodes for the warning bars.
    """
    request_id = data.get("request_id")

    async def _reply(payload: dict[str, Any]) -> None:
        payload.setdefault("action", "render_markdown_modal_result")
        if request_id is not None:
            payload["request_id"] = request_id
        try:
            await websocket.send(json.dumps(payload))
        except Exception:
            pass

    visible_tree = data.get("visible_tree")
    mode = str(data.get("mode") or "single").strip().lower()
    raw_max = data.get("max_chars")
    try:
        max_chars = int(raw_max) if raw_max is not None else None
    except Exception:
        max_chars = None

    # TIMESTAMP SORT (optional, forwarded from the dock's sort widget AND the
    # GLIMPSE markdown path through the same composer). sort_by is None |
    # 'created' | 'modified'; anything else normalizes to None (unsorted =
    # current behavior). sort_direction is 'asc' | 'desc' (default asc).
    _raw_sort = data.get("sort_by")
    sort_by = str(_raw_sort).strip().lower() if _raw_sort else None
    if sort_by not in ("created", "modified"):
        sort_by = None
    sort_direction = str(data.get("sort_direction") or "asc").strip().lower()
    if sort_direction not in ("asc", "desc"):
        sort_direction = "asc"

    # HEADINGS-ONLY (optional, forwarded from the dock's ribbon toggle AND the
    # GLIMPSE headings_only path through the same composer). Drops every note
    # body, leaving only heading/title lines. Orthogonal to sort/since; valid
    # in every mode. The composer's `headings_only` flag does the real work.
    headings_only = bool(data.get("headings_only"))

    # `since` FILTER (optional, forwarded from the dock's ribbon `since` field).
    # This is the DOM-source modal fail-fast guard for the SAME `since` the
    # GLIMPSE tool exposes; the actual prune is DELEGATED to the ONE shared
    # orchestrator apply_since_to_forest inside _build_modal_render_context.
    # We consult the SHARED classifier _classify_since_token here (the SAME
    # rule set the orchestrator uses) so form-detection + preconditions live in
    # ONE place; this guard only reacts + owns the one DOM-source-specific fact
    # (no slice group -> curated is invalid). Structured errors so the client
    # paints the yellow ribbon and refuses -- never a silent no-op:
    #   * item-count ('last N') -> needs NO sort; valid here.
    #   * time WINDOW ('1w'/...) -> needs an active created/modified sort.
    #   * 'curated' -> SLICE-ONLY (needs a slice group's tags); the DOM modal
    #     has none, so it is a loud error directing the user to Apply a slice.
    # The raw token is forwarded to the composer (no pre-parse here); the pure
    # module owns the grammar.
    _raw_since = data.get("since")
    since = str(_raw_since).strip() if _raw_since else ""
    if since:
        _mod_since_cls = _classify_since_token(since)
        if _mod_since_cls["error"]:
            await _reply({
                "success": False,
                "mode": mode,
                "error": _mod_since_cls["error"],
                "since_error": "since_parse_failed",
            })
            return
        if _mod_since_cls["requires_slice_group"]:
            # Form B ('curated') -- slice-only; the DOM modal has no slice group.
            await _reply({
                "success": False,
                "mode": mode,
                "error": (
                    "`since=curated` only applies to an applied slice (the "
                    "curation cursor needs a slice group's tags). Apply a slice "
                    "and set `since=curated` there, or use a time window like "
                    "'1w' / '3d' or an item count like 'last 10' here."
                ),
                "since_error": "curated_requires_slice",
            })
            return
        if _mod_since_cls["requires_sort"] and sort_by not in ("created", "modified"):
            await _reply({
                "success": False,
                "mode": mode,
                "error": (
                    "`since` requires an active Created or Modified sort (the "
                    "pivot is a branch date). Pick a sort, use an item count "
                    "('last N', which needs no sort), or clear `since`."
                ),
                "since_error": "since_requires_sort",
            })
            return

    if not isinstance(visible_tree, dict):
        await _reply({
            "success": False,
            "mode": mode,
            "error": "No visible_tree provided in render_markdown_modal payload",
        })
        return

    client = get_client()
    # ── MD_MODAL_PERF instrumentation (temporary, behavior-neutral) ──────────
    # Measures the true server-side wall time of a docked-modal render and logs
    # it via log_event (survives a client-side timeout -- the coroutine keeps
    # running even after the browser gave up). Also logs N (visible node count)
    # and D (max depth) so the scaling law can be read empirically: render two
    # trees of different N/D and see whether total_ms tracks N (~linear) or
    # N*D / N^2 (~quadratic). Reads land in the per-PID server log at
    # %LOCALAPPDATA%\\workflowy-mcp\\logs\\workflowy-mcp-server-<pid>.log --
    # grep for [MD_MODAL_PERF]. Remove once the dominant term is identified.
    def _md_perf_tree_dims(vt: Any) -> tuple[int, int]:
        """(node_count, max_depth) of the visible_tree payload. Best-effort."""
        try:
            root = vt.get("root") if isinstance(vt, dict) else None
            children_top = vt.get("children") if isinstance(vt, dict) else None
            if isinstance(root, dict):
                top = dict(root)
                if isinstance(children_top, list):
                    top = {**root, "children": children_top}
                tops = [top]
            elif isinstance(vt, dict):
                tops = [vt]
            else:
                return (0, 0)
            n = 0
            max_d = 0

            def _walk(node: Any, d: int) -> None:
                nonlocal n, max_d
                if not isinstance(node, dict):
                    return
                n += 1
                if d > max_d:
                    max_d = d
                for ch in (node.get("children") or []):
                    _walk(ch, d + 1)

            for t in tops:
                _walk(t, 0)
            return (n, max_d)
        except Exception:
            return (0, 0)

    _perf_n, _perf_d = _md_perf_tree_dims(visible_tree)
    _perf_t0 = time.perf_counter()
    try:
        if mode == "snapshot":
            result = client.compose_markdown_modal_snapshot(
                visible_tree,
                note_source="dom",
                max_chars=max_chars,
                sort_by=sort_by,
                sort_direction=sort_direction,
                headings_only=headings_only,
                since=since,
            )
            await _reply({
                "success": bool(result.get("success", False)),
                "mode": "snapshot",
                "renders": result.get("renders", {}),
                # How `renders` is keyed: 'row' (triple key via the row-identity
                # (uuid, ancestor_path, occurrence), used when sorted because a
                # uuid recurs) or 'uuid' (unsorted). The client mirrors this in
                # dockedServerRowKey so snapshot lookups never collide.
                "render_keyed_by": result.get("render_keyed_by", "uuid"),
                # ORDERED tree-view rows (present only when sort_by is active;
                # None/absent on the unsorted path so the browser keeps its DOM
                # walk). Carried verbatim so the top-half list can mirror the
                # sorted document the bottom half renders.
                "rows": result.get("rows"),
                "root_matched": bool(result.get("root_matched", False)),
                "cache_stale": bool(result.get("cache_stale", False)),
                "stale_nodes": result.get("stale_nodes", []),
                # `since` echo so the client can show the active window +
                # an empty-window notice in the footer status line.
                "since_applied": result.get("since_applied"),
                "empty_window": bool(result.get("empty_window", False)),
                "error": result.get("error"),
            })
            _perf_ms = (time.perf_counter() - _perf_t0) * 1000.0
            log_event(
                f"render mode=snapshot N={_perf_n} D={_perf_d} "
                f"sort={sort_by or 'none'}/{sort_direction} "
                f"headings_only={headings_only} since={since or '-'} "
                f"rows={len(result.get('renders') or {})} "
                f"total_ms={_perf_ms:.1f}",
                "MD_MODAL_PERF",
            )
        elif mode == "rows_only":
            # FIX 2 corollary (⑥b, Dan, this session): the FROZEN-DOM-SINGLE
            # ordered-rows response. In FROZEN-DOM-SINGLE mode a large DOM tree
            # is rendered ONE row per click on demand (no all-rows snapshot --
            # that compose is what hung). But when a chronological sort is
            # active in that state, the top-half tree-view list must follow the
            # SAME reordered tree the per-row renders will use (a document-order
            # DOM walk cannot, because the trie-merge re-emits straddled
            # ancestors), and each row must carry its (uuid, ancestor_path,
            # occurrence) triple so the subsequent single render is
            # occurrence-exact. So we build the SAME render context the
            # snapshot/single paths build (applying the sort + `since` prune to
            # produce render_root) and emit ONLY the ordered rows via the
            # existing _build_modal_rows authority -- NO per-row markdown
            # compose, so this is O(N) and never reintroduces the hang. It
            # reuses compose_markdown_modal_rows (a thin context-build + rows
            # emit), so there is no new row-identity code and it cannot drift
            # from the snapshot/single row identity.
            result = client.compose_markdown_modal_rows(
                visible_tree,
                note_source="dom",
                sort_by=sort_by,
                sort_direction=sort_direction,
                since=since,
            )
            await _reply({
                "success": bool(result.get("success", False)),
                "mode": "rows_only",
                # ORDERED tree-view rows (present when sort_by is active; the
                # client only requests rows_only in that case). Carried verbatim
                # so the frozen top-half list mirrors the sorted render tree.
                "rows": result.get("rows"),
                "render_keyed_by": result.get("render_keyed_by", "row"),
                "root_matched": bool(result.get("root_matched", False)),
                "cache_stale": bool(result.get("cache_stale", False)),
                "stale_nodes": result.get("stale_nodes", []),
                "since_applied": result.get("since_applied"),
                "empty_window": bool(result.get("empty_window", False)),
                "error": result.get("error"),
            })
            _perf_ms = (time.perf_counter() - _perf_t0) * 1000.0
            log_event(
                f"render mode=rows_only N={_perf_n} D={_perf_d} "
                f"sort={sort_by or 'none'}/{sort_direction} "
                f"since={since or '-'} "
                f"rows={len(result.get('rows') or [])} "
                f"total_ms={_perf_ms:.1f}",
                "MD_MODAL_PERF",
            )
        else:
            focus_leaf = data.get("focus_leaf") or data.get("focus_uuid")
            # OCCURRENCE-EXACT focus (sorted DOM single path): when the client
            # sends the row's root-first ancestor chain, compose_markdown_modal
            # _view builds the option-Y path DIRECTLY from it (vs the ambiguous
            # parent-chain walk that can't tell two re-emitted occurrences of a
            # uuid apart). Absent on the unsorted path -> legacy walk.
            _fap = data.get("focus_ancestor_path")
            focus_ancestor_path = (
                [str(p) for p in _fap] if isinstance(_fap, list) else None
            )
            # OCCURRENCE-EXACT (sorted DOM single path): the client also echoes
            # the clicked row's occurrence ordinal, so compose_markdown_modal_
            # view can resolve the EXACT index path among repeated (uuid,
            # ancestor_path) re-emissions (symptom-#5 fix, DOM-sorted twin of
            # the slice path). Absent/None on the unsorted path -> defaults to 0
            # in the resolver, which is correct there (uuid is unique).
            _focc = data.get("focus_occurrence")
            focus_occurrence = int(_focc) if isinstance(_focc, int) else None
            result = client.compose_markdown_modal_view(
                visible_tree,
                str(focus_leaf) if focus_leaf else None,
                note_source="dom",
                max_chars=max_chars,
                sort_by=sort_by,
                sort_direction=sort_direction,
                focus_ancestor_path=focus_ancestor_path,
                focus_occurrence=focus_occurrence,
                headings_only=headings_only,
                since=since,
            )
            await _reply({
                "success": bool(result.get("success", False)),
                "mode": "single",
                "markdown": result.get("markdown", ""),
                "truncated": bool(result.get("truncated", False)),
                "root_matched": bool(result.get("root_matched", False)),
                "cache_stale": bool(result.get("cache_stale", False)),
                "stale_nodes": result.get("stale_nodes", []),
                "since_applied": result.get("since_applied"),
                "empty_window": bool(result.get("empty_window", False)),
                "error": result.get("error"),
            })
            _perf_ms = (time.perf_counter() - _perf_t0) * 1000.0
            _perf_md_len = len(result.get("markdown") or "")
            log_event(
                f"render mode=single N={_perf_n} D={_perf_d} "
                f"sort={sort_by or 'none'}/{sort_direction} "
                f"headings_only={headings_only} since={since or '-'} "
                f"focus_leaf={str(focus_leaf) if focus_leaf else '-'} "
                f"md_len={_perf_md_len} total_ms={_perf_ms:.1f}",
                "MD_MODAL_PERF",
            )
    except Exception as e:  # noqa: BLE001
        _perf_ms = (time.perf_counter() - _perf_t0) * 1000.0
        log_event(
            f"render mode={mode} N={_perf_n} D={_perf_d} FAILED after "
            f"total_ms={_perf_ms:.1f}: {e}",
            "MD_MODAL_PERF",
        )
        log_event(f"render_markdown_modal handler error: {e}", "WS_HANDLER")
        await _reply({
            "success": False,
            "mode": mode,
            "error": str(e),
        })


# @beacon[
#   id=f8policy@handle-compile-slice-search,
#   role=async _handle_compile_slice_search(data, websocket),
#   slice_labels=f8-expand,ra-websocket,nexus--glimpse-extension,
#   kind=ast,
#   comment=WebSocket handler for the slice-group copy button (action=compile_slice_search). Browser-initiated correlated request (client-minted request_id). TASK-DISPATCHED (NOT inline) so it can do a NESTED Direction-A get_slice_group_config round-trip back to the ORIGINATING tab without deadlocking the single websocket_handler pump. Reads the live slice-group config from that tab, resolves the requested group_id (or active group), and compiles the Workflowy membership search string via the single Python compiler compile_slice_search_expression (#P -#P--deprecated OR ...). Replies compile_slice_search_result with request_id + expression.
# ]
async def _handle_compile_slice_search(data: dict[str, Any], websocket) -> None:
    """Compile a slice group's Workflowy membership search string, server-side.

    Flow (the copy-button round-trip):
      1. The browser (a slice-group copy button) mints a client-side
         ``request_id`` and sends ``compile_slice_search`` with its own
         ``endpoint_id`` and the ``group_id`` to compile.
      2. The broker routes this browser-initiated correlated request to the
         PRIMARY WORKER (this server) and records origin=tab for the reply.
      3. THIS handler does a NESTED Direction-A ``get_slice_group_config``
         request back to the ORIGINATING tab (targeted by endpoint_id) to read
         the LIVE slice-group + postfix config. The server is the SINGLE
         settings reader (one source of truth), even though the tab already
         knows the values — this keeps the compile logic server-only and
         future-proof for the no-DOM F8 projector.
      4. Resolve the requested group (by group_id; fall back to the active
         group), then compile via ``compile_slice_search_expression`` — the
         ONE Python compiler shared with Phase 1 membership.
      5. Reply ``compile_slice_search_result`` (echoing request_id) so the
         broker routes it back to ONLY the originating tab; the tab copies the
         returned string to the clipboard.

    DEADLOCK NOTE: this handler MUST be dispatched as a task (see
    websocket_handler), never awaited inline, because step 3 awaits a frame
    that the websocket_handler pump must read+enqueue — awaiting it inline
    would block the very loop that fills the queue.
    """
    request_id = data.get("request_id")
    group_id = data.get("group_id")
    endpoint_id = data.get("endpoint_id")

    async def _reply(payload: dict[str, Any]) -> None:
        payload.setdefault("action", "compile_slice_search_result")
        if request_id is not None:
            payload["request_id"] = request_id
        try:
            await websocket.send(json.dumps(payload))
        except Exception:
            pass

    if request_id is None:
        # Without a correlation id the reply cannot route back to the tab;
        # fail loudly in the log (the strict client reader would drop it).
        log_event(
            "compile_slice_search received with no request_id; dropping.",
            "WS_HANDLER",
        )
        return

    try:
        client = get_client()
        ws_conn, ws_queue = get_ws_connection()
        if not (ws_conn and ws_queue):
            await _reply({
                "success": False,
                "error": (
                    "No live Workflowy tab connected; cannot read slice-group "
                    "config to compile the search string."
                ),
            })
            return

        # Nested Direction-A read, targeted at the ORIGINATING tab so we get
        # the freshest in-memory settings (the very group the user just
        # edited/clicked). target_tab accepts an endpoint_id; tab_optional
        # falls back to a deterministic tab only if no endpoint_id was sent.
        reply = await client._ws_request_response(
            "get_slice_group_config",
            ws_connection=ws_conn,
            ws_queue=ws_queue,
            target_tab=str(endpoint_id) if endpoint_id else None,
            tab_optional=not bool(endpoint_id),
            timeout_s=15.0,
        )

        groups = reply.get("expand_groups") or []
        active_group_id = reply.get("active_group")
        deprecated_postfix = (
            str(reply.get("f8_postfix_deprecated") or DEFAULT_DEPRECATED_POSTFIX)
        )

        # Resolve the requested group by id; fall back to the active group,
        # then to the first group. Fail loudly if there are no groups at all.
        chosen = None
        if isinstance(groups, list) and groups:
            if group_id:
                chosen = next(
                    (g for g in groups if isinstance(g, dict) and g.get("id") == group_id),
                    None,
                )
            if chosen is None and active_group_id:
                chosen = next(
                    (g for g in groups if isinstance(g, dict) and g.get("id") == active_group_id),
                    None,
                )
            if chosen is None:
                chosen = groups[0] if isinstance(groups[0], dict) else None

        if not isinstance(chosen, dict):
            await _reply({
                "success": False,
                "error": "No slice group available to compile a search string.",
            })
            return

        prefixes = chosen.get("prefixes") or []
        # Stored prefixes are canonical ('#'-less); the compiler re-adds '#'.
        prefixes = [str(p).lstrip("#").strip() for p in prefixes if str(p).strip()]

        # Scan the cache for this group's deprecated MIDDLE-SEGMENT variants so
        # the compiled search enumerates them explicitly (Workflowy has no
        # wildcard). Same read the Apply-slice render handler does; needs the
        # group's root_uuid + the cache map.
        root_uuid = str(chosen.get("root_uuid") or "").strip()
        auto_expand_postfix = str(reply.get("f8_postfix_auto_expand") or DEFAULT_AUTO_EXPAND_POSTFIX)
        suppress_postfix = str(reply.get("f8_postfix_suppress") or DEFAULT_SUPPRESS_POSTFIX)
        try:
            _all_nodes = client._get_nodes_export_cache_nodes() or []
            _cache_by_id = {
                str(n["id"]): n for n in _all_nodes if isinstance(n, dict) and n.get("id")
            }
        except Exception:
            _cache_by_id = {}

        # VARIANT-COMPLETENESS GUARD (Dan + GPT-5.5, July 2026). To enumerate
        # every middle-segment deprecated variant we MUST be able to scan the
        # group's subtree. If the group has NO root_uuid, or the root is absent
        # from the cache, or the cache is empty, we CANNOT discover variants --
        # so a compiled search would carry ONLY the base -#P--deprecated guard
        # and would silently RE-ADMIT any #P-<middle>--deprecated the user
        # deprecated (a non-equivalent, subtly-wrong search). Rather than copy
        # that, we refuse with a clear, actionable message. NOTE: unlike the
        # Apply-slice render, the copy button does NOT already require a
        # root_uuid, so this guard is where that requirement is enforced for
        # the search string. (Enhancing root_uuid handling for slice groups is
        # a tracked TODO; until then, refusing beats a silently-wrong paste.)
        _root_in_cache = bool(root_uuid) and root_uuid in _cache_by_id
        if not _root_in_cache:
            await _reply({
                "success": False,
                "group_id": chosen.get("id"),
                "group_name": chosen.get("name"),
                "variant_incomplete": True,
                "error": (
                    "Cannot compile a variant-complete Workflowy search for this "
                    "slice: "
                    + (
                        "the slice group has no Root UUID"
                        if not root_uuid
                        else f"the Root UUID {root_uuid!r} is not in the "
                        "/nodes-export cache (refresh the cache)"
                    )
                    + ". Without scanning the group's subtree the search could "
                    "not enumerate the deprecated middle-segment tag variants, "
                    "so it would silently re-admit deprecated nodes. Set the "
                    "group's Root UUID (update_slice_group) and/or refresh the "
                    "nodes cache, then retry. (The server-side slice "
                    "render/GLIMPSE is unaffected -- only this copy-to-search "
                    "shortcut needs the scan.)"
                ),
            })
            return

        _dep_variants = collect_deprecated_variant_tags(
            _cache_by_id,
            root_uuid,
            prefixes,
            deprecated_postfix=deprecated_postfix,
            auto_expand_postfix=auto_expand_postfix,
            suppress_postfix=suppress_postfix,
        )
        _compiled = compile_slice_search_expression(
            prefixes,
            deprecated_postfix=deprecated_postfix,
            deprecated_variants_by_prefix=_dep_variants,
        )

        # TOO-MANY-VARIANTS REFUSAL: with the middle-segment wildcard, the
        # per-prefix deprecated-variant negations can EXPLODE past the cap
        # (Workflowy can't wildcard them). When that happens the compiler
        # returns search_string=None; the copy button has nothing safe to paste,
        # so we reply success=False with an actionable message the client can
        # surface (rather than copying a broken/gigantic string).
        if _compiled.get("too_many_variants"):
            await _reply({
                "success": False,
                "group_id": chosen.get("id"),
                "group_name": chosen.get("name"),
                "too_many_variants": True,
                "term_count": int(_compiled.get("term_count") or 0),
                "max_terms": int(_compiled.get("max_terms") or 0),
                "error": (
                    "This slice has too many deprecated tag variants "
                    f"({_compiled.get('term_count')} search terms; cap "
                    f"{_compiled.get('max_terms')}) to express as a single "
                    "Workflowy search (Workflowy has no tag wildcard). The "
                    "server-side slice render/GLIMPSE is unaffected -- only the "
                    "copy-to-search-box shortcut is unavailable for this slice."
                ),
            })
            return

        expression = _compiled.get("search_string") or ""
        await _reply({
            "success": True,
            "group_id": chosen.get("id"),
            "group_name": chosen.get("name"),
            "expression": expression,
            "empty": not bool(expression),
        })
    except Exception as e:  # noqa: BLE001
        log_event(f"compile_slice_search handler error: {e}", "WS_HANDLER")
        await _reply({"success": False, "error": str(e)})


# @beacon[
#   id=f8policy@handle-f8-expansion-plan,
#   role=async _handle_f8_expansion_plan(data, websocket),
#   slice_labels=f8-expand,ra-websocket,nexus--glimpse-extension,
#   kind=ast,
#   comment=WebSocket handler for the live F8 keypress (action=f8_expansion_plan). Browser-initiated correlated request (client-minted request_id) carrying the visible DOM subtree. TASK-DISPATCHED (NOT inline) -- twin of _handle_compile_slice_search -- because it does the SAME nested Direction-A get_slice_group_config round-trip back to the originating tab to read the active slice group's prefixes + the live postfix config (one settings reader, no client-side policy). Then runs Phase 0 (validate_subtree_against_cache, fail-closed) and Phase 2 (build_expansion_plan) over the validated visible tree and replies f8_expansion_plan_result (echoing request_id) with {collapse_suppressed, collapse_deprecated, expand, warnings} for the client to execute mechanically. No fallback: on validation failure or no live tab it replies with an error the client surfaces loudly.
# ]
async def _handle_f8_expansion_plan(data: dict[str, Any], websocket) -> None:
    """Compute the live F8 expansion plan server-side from the visible tree.

    Flow (the F8-keypress round-trip; mirrors _handle_compile_slice_search):
      1. The browser's F8 keypress mints a client-side ``request_id``,
         serializes its currently-VISIBLE DOM subtree (the same
         ``{root, children}`` payload the docked modal uses), and sends
         ``f8_expansion_plan`` with its own ``endpoint_id`` (+ optional
         ``group_id``).
      2. The broker routes this browser-initiated correlated request to the
         PRIMARY WORKER (this server) and records origin=tab for the reply.
      3. THIS handler does a NESTED Direction-A ``get_slice_group_config``
         request back to the ORIGINATING tab to read the LIVE slice-group +
         postfix config. The server is the SINGLE settings reader (one source
         of truth) -- the client never decides policy, it only realizes the
         returned UUID sets.
      4. Resolve the active (or requested) group, then run Phase 0
         (``validate_subtree_against_cache`` -- strict, fail-closed) and
         Phase 2 (``build_expansion_plan``) over the validated visible tree.
      5. Reply ``f8_expansion_plan_result`` (echoing request_id) so the broker
         routes it back to ONLY the originating tab, carrying
         ``{collapse_suppressed, collapse_deprecated, expand, warnings}``
         (or ``error`` on failure -- NO silent fallback).

    DEADLOCK NOTE: like _handle_compile_slice_search, this handler MUST be
    dispatched as a task (see websocket_handler), never awaited inline,
    because step 3 awaits a frame that the websocket_handler pump must
    read+enqueue -- awaiting it inline would block the very loop that fills
    the queue.
    """
    request_id = data.get("request_id")
    group_id = data.get("group_id")
    endpoint_id = data.get("endpoint_id")
    visible_tree = data.get("visible_tree")
    # MANUAL-F8 OVERRIDE (Dan, July 2026): the live Workflowy search string the
    # client read from the DOM. When a non-empty string is present, the slice's
    # BASE prefixes are derived from IT (the search box IS what produced the
    # visible tree) instead of from any stored/active slice group -- this is the
    # fix for the active-group/search-box divergence that collapsed source under
    # a single-tag active group. null/absent => no search active => no prefixes
    # (global-never-expand still applies). The active-group resolution below is
    # retained ONLY as the no-search-string fallback.
    search_string = data.get("search_string")

    async def _reply(payload: dict[str, Any]) -> None:
        payload.setdefault("action", "f8_expansion_plan_result")
        if request_id is not None:
            payload["request_id"] = request_id
        try:
            await websocket.send(json.dumps(payload))
        except Exception:
            pass

    if request_id is None:
        # Without a correlation id the reply cannot route back to the tab;
        # fail loudly in the log (the strict client reader would drop it).
        log_event(
            "f8_expansion_plan received with no request_id; dropping.",
            "WS_HANDLER",
        )
        return

    # Resolve the visible tree root the Phase functions consume. The client
    # sends the same successful ``{success, root:{id,name,note}, children}``
    # payload the docked modal / bulk handlers use; build the canonical
    # ``{id, name, note, children}`` root from it.
    if not isinstance(visible_tree, dict) or visible_tree.get("success") is False:
        await _reply({
            "success": False,
            "error": "f8_expansion_plan requires a successful visible_tree payload",
        })
        return
    root_node = visible_tree.get("root") if isinstance(visible_tree.get("root"), dict) else None
    if root_node is None:
        await _reply({"success": False, "error": "visible_tree payload missing root"})
        return
    walk_root = {
        "id": root_node.get("id"),
        "name": root_node.get("name") or "",
        "note": root_node.get("note") or "",
        "children": visible_tree.get("children") or [],
    }

    try:
        client = get_client()
        ws_conn, ws_queue = get_ws_connection()
        if not (ws_conn and ws_queue):
            await _reply({
                "success": False,
                "error": (
                    "No live Workflowy tab connected; cannot read slice-group "
                    "config to compute the F8 expansion plan."
                ),
            })
            return

        # Nested Direction-A read, targeted at the ORIGINATING tab so we get
        # the freshest in-memory settings (same pattern as the copy button).
        reply = await client._ws_request_response(
            "get_slice_group_config",
            ws_connection=ws_conn,
            ws_queue=ws_queue,
            target_tab=str(endpoint_id) if endpoint_id else None,
            tab_optional=not bool(endpoint_id),
            timeout_s=15.0,
        )

        groups = reply.get("expand_groups") or []
        active_group_id = reply.get("active_group")
        auto_expand_postfix = str(reply.get("f8_postfix_auto_expand") or DEFAULT_AUTO_EXPAND_POSTFIX)
        suppress_postfix = str(reply.get("f8_postfix_suppress") or DEFAULT_SUPPRESS_POSTFIX)
        deprecated_postfix = str(reply.get("f8_postfix_deprecated") or DEFAULT_DEPRECATED_POSTFIX)
        global_never_expand = reply.get("f8_global_never_expand_tags")
        if not isinstance(global_never_expand, list):
            global_never_expand = []

        # ----------------------------------------------------------------
        # RESOLVE THE BASE PREFIXES (manual-F8 override vs. fallback).
        # ----------------------------------------------------------------
        # PRIMARY PATH (Dan, July 2026): a manual F8 derives its slice prefixes
        # from the LIVE SEARCH STRING the client read off the DOM -- because the
        # search box is precisely what produced the visible tree we are about to
        # plan over. This decouples manual F8 from any stored/active slice group
        # (the source of the active-group/search-box divergence bug: a single-
        # tag active group made the multi-tag source tree look non-live and the
        # dead-limb promotion collapsed a blank ancestor over it). The postfix
        # words + global-never-expand list are STILL read from options above --
        # only the base prefixes change source. ``chosen`` is resolved purely
        # for diagnostic labeling (group_name) and is OPTIONAL on this path.
        #
        # FALLBACK PATH: no search string (search box empty) -> derive nothing
        # from a group either; run Phase 2 with NO base prefixes. That yields a
        # plan driven ONLY by global-never-expand tags (exact-tag matches, which
        # are prefix-independent), which is still useful. We DO still resolve a
        # group for the diag label when one exists, but its prefixes are NOT
        # used and a missing group is NOT an error anymore.
        chosen = None
        if isinstance(groups, list) and groups:
            if group_id:
                chosen = next(
                    (g for g in groups if isinstance(g, dict) and g.get("id") == group_id),
                    None,
                )
            if chosen is None and active_group_id:
                chosen = next(
                    (g for g in groups if isinstance(g, dict) and g.get("id") == active_group_id),
                    None,
                )
            if chosen is None:
                chosen = groups[0] if isinstance(groups[0], dict) else None

        if isinstance(search_string, str) and search_string.strip():
            # Override: parse the free-form search into canonical base prefixes
            # (harvest '#'-tags, strip --<postfix> variants, de-dupe) using the
            # LIVE postfixes. Group prefixes are intentionally ignored here.
            active_prefixes = parse_search_string_to_base_prefixes(
                search_string,
                auto_expand_postfix=auto_expand_postfix,
                suppress_postfix=suppress_postfix,
                deprecated_postfix=deprecated_postfix,
            )
            prefix_source = "search_string"
        else:
            # Fallback: no active search -> no base prefixes. (Deliberately NOT
            # falling back to the active group's prefixes -- the active-group
            # concept is being retired; F8 is search-box-driven. Global-never-
            # expand still applies in Phase 2.)
            active_prefixes = []
            prefix_source = "none (no search string; global-never-expand only)"

        # Null-safe diag labels: ``chosen`` may legitimately be None now (manual
        # F8 with a search string but no stored groups). Only used for labeling.
        chosen_id = chosen.get("id") if isinstance(chosen, dict) else None
        chosen_name = chosen.get("name") if isinstance(chosen, dict) else None

        # Build the cache map the Phase-0 validator consumes (flat node list
        # keyed by id; each node carries parent_id). Same idiom as the bulk
        # handlers (client._get_nodes_export_cache_nodes()).
        all_nodes = client._get_nodes_export_cache_nodes() or []
        cache_by_id: dict[str, dict[str, Any]] = {
            str(n["id"]): n for n in all_nodes if isinstance(n, dict) and n.get("id")
        }

        # PHASE 0 -- strict, fail-closed validation of the visible tree against
        # the cache. On any divergence (missing node / moved edge) we return
        # the error verbatim so the client surfaces it (no silent fallback);
        # the user refreshes the nodes cache and retries.
        validation = validate_subtree_against_cache(walk_root, cache_by_id)
        if not validation.get("ok"):
            await _reply({
                "success": False,
                "error": validation.get("error") or "visible_tree_cache_mismatch",
                "message": validation.get("message"),
                "details": validation.get("details"),
                "group_id": chosen_id,
                "group_name": chosen_name,
            })
            return

        # DIAGNOSTIC (informational only; does NOT gate the plan): compare the
        # serialized DOM edges against the cache parent_id and log+return the
        # rich mismatch rows. This is the empirical instrument for finding WHY
        # the old strict edge check tripped (search-mode serialization vs the
        # canonical tree) instead of theorizing. Remove once understood.
        edge_diag = diagnose_subtree_edges(walk_root, cache_by_id)
        try:
            _em = edge_diag.get("edge_mismatches") or []
            _ms = edge_diag.get("missing") or []
            log_event(
                f"F8 edge-diagnostic: checked={edge_diag.get('checked')} "
                f"edge_mismatches={len(_em)} missing={len(_ms)} "
                f"root_id={edge_diag.get('root_id')} root_name={edge_diag.get('root_name')!r}",
                "F8_DIAG",
            )
            for row in _em[:25]:
                log_event(
                    "F8 edge-mismatch: node={node} name={node_name!r} "
                    "dom_parent={dom_parent} dom_parent_name={dom_parent_name!r} "
                    "cache_parent={cache_parent} cache_parent_name={cache_parent_name!r}".format(**row),
                    "F8_DIAG",
                )
        except Exception:
            pass

        # PHASE 2 -- compute the expansion plan over the validated DOM tree
        # with the active group's prefixes + the live postfix config.
        plan = build_expansion_plan(
            walk_root,
            active_prefixes,
            auto_expand_postfix=auto_expand_postfix,
            suppress_postfix=suppress_postfix,
            deprecated_postfix=deprecated_postfix,
            global_never_expand_tags=global_never_expand,
        )

        # DEFINITIVE DIAGNOSTIC (temporary -- F8 over-collapse hunt, July 2026):
        # build a plan_diag dict naming the EXACT resolved config + the resolved
        # NAME of every collapse/expand target, so we can see which node is
        # hiding the source without theorizing. We BOTH log it server-side AND
        # attach it to the reply frame (below) so the client can print it to the
        # browser console (same channel as edge_diagnostic) -- the page console
        # is where the user is watching. _name_for() resolves a target UUID to
        # its cache name (falls back to the visible-tree name). Remove this block
        # + the reply's plan_diag once the over-collapse cause is confirmed.
        plan_diag: dict[str, Any] = {}
        try:
            _vis_names: dict[str, Any] = {}
            def _collect_vis(n: dict[str, Any]) -> None:
                if not isinstance(n, dict):
                    return
                nid = n.get("id")
                if nid:
                    _vis_names[str(nid)] = n.get("name")
                for ch in (n.get("children") or []):
                    _collect_vis(ch)
            _collect_vis(walk_root)
            def _name_for(uid: str) -> Any:
                node = cache_by_id.get(str(uid))
                if isinstance(node, dict) and node.get("name") is not None:
                    return node.get("name")
                return _vis_names.get(str(uid))
            plan_diag = {
                "group_id": chosen_id,
                "group_name": chosen_name,
                "prefix_source": prefix_source,
                "active_prefixes": active_prefixes,
                "auto_expand_postfix": auto_expand_postfix,
                "suppress_postfix": suppress_postfix,
                "deprecated_postfix": deprecated_postfix,
                "global_never_expand": global_never_expand,
                "collapse_suppressed": [
                    {"uuid": _u, "name": _name_for(_u)}
                    for _u in (plan.get("collapse_suppressed") or [])
                ],
                "collapse_deprecated": [
                    {"uuid": _u, "name": _name_for(_u)}
                    for _u in (plan.get("collapse_deprecated") or [])
                ],
                "expand": [
                    {"uuid": _u, "name": _name_for(_u)}
                    for _u in (plan.get("expand") or [])
                ],
            }
            log_event(
                "F8 PLAN-DIAG: group_id={gid!r} group_name={gname!r} "
                "prefix_source={psrc!r} active_prefixes={pre!r} auto={ax!r} "
                "suppress={sx!r} deprecated={dx!r} global_never_expand={gne!r}".format(
                    gid=chosen_id, gname=chosen_name, psrc=prefix_source,
                    pre=active_prefixes, ax=auto_expand_postfix,
                    sx=suppress_postfix, dx=deprecated_postfix,
                    gne=global_never_expand,
                ),
                "F8_DIAG",
            )
            for _bucket in ("collapse_suppressed", "collapse_deprecated", "expand"):
                for _row in plan_diag.get(_bucket, []):
                    log_event(
                        "F8 PLAN-DIAG: {b} target={u} name={nm!r}".format(
                            b=_bucket, u=_row.get("uuid"), nm=_row.get("name"),
                        ),
                        "F8_DIAG",
                    )
        except Exception:
            pass

        await _reply({
            "success": True,
            "group_id": chosen_id,
            "group_name": chosen_name,
            "collapse_suppressed": plan.get("collapse_suppressed", []),
            "collapse_deprecated": plan.get("collapse_deprecated", []),
            "expand": plan.get("expand", []),
            # --- Tier-2 deferred-on-scroll metadata: the gating map lets the
            #     client 'active slice watcher' hold a nested collapse until its
            #     enclosing expansion(s) have fired (asymmetric-merge requirement;
            #     a collapse with no expansion ancestor maps to [] = fire freely).
            #     Harmless to the one-shot F8 executor, which ignores them. ---
            # ⚙️ DISAMBIGUATION (this is the _handle_f8_expansion_plan reply): a
            #    BYTE-IDENTICAL-looking pending_expand_ids/collapse_ids/gated_by
            #    triple also lives in _handle_render_slice_modal below (search
            #    'RAW-DUMP CELL'). They are NOT the same: HERE plan is always set
            #    (bare plan.get); THERE it may be None (guarded (plan or {}).get).
            #    If you are editing one, make sure you have the right one -- match
            #    on THIS comment / the surrounding handler, not just the triple.
            "pending_expand_ids": plan.get("pending_expand_ids", []),
            "pending_collapse_ids": plan.get("pending_collapse_ids", []),
            "pending_collapse_gated_by": plan.get("pending_collapse_gated_by", {}),
            "warnings": plan.get("warnings", []),
            # DIAGNOSTIC payload (informational): the client console-logs this so
            # we can see the exact DOM-vs-cache edge divergences live.
            "edge_diagnostic": edge_diag,
            # DEFINITIVE DIAGNOSTIC (temporary -- F8 over-collapse hunt): named
            # collapse/expand targets + resolved config; client prints to the
            # page console. Remove with the plan_diag-building block above.
            "plan_diag": plan_diag,
        })
    except Exception as e:  # noqa: BLE001
        log_event(f"f8_expansion_plan handler error: {e}", "WS_HANDLER")
        await _reply({"success": False, "error": str(e)})


# @beacon[
#   id=slice-groups@_handle_render_slice_modal,
#   role=async _handle_render_slice_modal(data, websocket) | _slice_row_key(row),
#   slice_labels=f8-expand,nexus--md-preview,ra-websocket,nexus--glimpse-extension,core-v1-keep,
#   kind=ast,
#   comment=Apply-slice Tier-1 handler (action=render_slice_modal): the docked Markdown modal sourced from the CACHE-PROJECTED slice group instead of the live virtualized DOM. Browser-initiated correlated request (client-minted request_id); TASK-DISPATCHED (NOT inline) -- twin of _handle_f8_expansion_plan / _handle_compile_slice_search -- because it does the SAME nested Direction-A get_slice_group_config round-trip back to the originating tab, which would deadlock the single websocket_handler pump if awaited inline. Resolves the requested slice group (by group_id, else active), then runs the SHARED cache-projection funnel project_slice_final_subtree (Phase 1 build_slice_subtree_from_cache -> Phase 2 build_expansion_plan -> Phase 3 apply_expansion_plan_to_subtree -> Phase 4 prune_collapsed_leaf_zombies) -- the EXACT SAME funnel _glimpse_slice_group_from_cache calls, so the Apply-slice modal and the slice-group GLIMPSE can never diverge on the projection (incl. the Phase-4 render-only zombie prune, the deliberate divergence from the live Workflowy expansion state) -- then _build_markdown_preview_from_tree (the SAME shared composer the live-DOM modal uses) with the _root_in_non_md_file_from_cache seed. Returns ONE Markdown STRING that is complete BY CONSTRUCTION (cache-sourced, not virtualized), so the dock can display it with no scroll/F8/refresh-dance and the client suppresses the scroll-to-bottom warning (cache_sourced=true). Replies render_slice_modal_result echoing request_id so the broker routes it to ONLY the originating tab. | Build the stable STRING key for a tree-view row's (uuid, ancestor_path, occurrence) identity triple, used both to key the Apply-slice SNAPSHOT map server-side and (echoed by the client on a row click) to select the exact occurrence in the SINGLE per-row path. NUL-joined ancestor_path so it cannot collide with a uuid; occurrence suffixed. Deterministic + pure -- the same row produces the same key on the original render and on any re-projection (MATCH = EMIT).,
# ]
def _slice_row_key(row: dict[str, Any]) -> str:
    """Stable string key for a row's (uuid, ancestor_path, occurrence) triple.

    The snapshot map is keyed by this string (uuid alone is NOT unique once a
    timestamp sort re-emits straddled ancestors), and the client echoes the
    same triple back on a row click so the SINGLE path can re-select the exact
    occurrence. Pure + deterministic so the key is identical on the original
    render and on any later re-projection.
    """
    uuid = str(row.get("uuid") or "")
    ancestor_path = row.get("ancestor_path") or []
    occ = int(row.get("occurrence") or 0)
    # \x1f (unit separator) cannot appear in a UUID, so this round-trips
    # unambiguously back to (uuid, ancestor_path, occurrence) if ever needed.
    path_str = "\x1f".join(str(p) for p in ancestor_path)
    return f"{uuid}\x1f|{path_str}\x1f#{occ}"


# @beacon[
#   id=slice-groups@compose-render-scope,
#   role=_compose_render_scope(kind, group_id, group_name, root_uuid, sort_by, sort_direction, since, headings_only),
#   slice_labels=f8-expand,nexus--md-preview,ra-websocket,nexus--glimpse-extension,core-v1-keep,
#   kind=ast,
#   comment=Build the SERVER-AUTHORITATIVE render_scope echo object for a cache-projected docked-modal render. This is the ONE object every consumer (client adoptRenderScope -> per-tab render state + ribbon widgets + footer; and the MCP push tool output) treats as the normalized ground truth of what was ACTUALLY rendered, regardless of which SURFACE (ribbon click or MCP glimpse() call) triggered the render (Dan's 'server is the one choke point' model, Option Y). Carries ONLY the normalized structured render-defining fields: scope identity (kind/group_id/group_name/root_uuid) + view params (sort_by/sort_direction/since/headings_only). There is DELIBERATELY no pre-composed display string -- the status footer is the ONE consumer that renders a human string, and it composes it from THESE fields (so string-composition lives in exactly one place; an earlier design shipped a redundant server-baked display_label AND the footer's own composer, a split-brain that was removed). kind is 'slice' (group at its own root), 'slice_override' (group tags scoped to an override root), 'raw_root' (bare root_uuid raw dump, no group -> the footer labels it 'raw dump of <root8>', which is what fixes the old '(unknown group)' for a root push), or 'lightning_rod' (a temporary Lightning Rod selection via the `lightning` param, which takes PRECEDENCE). LIGHTNING SELECTION (Aug 2026, the (B) opaque-selection refactor, NO LEGACY MIRRORS): a lightning render carries ONE opaque `selection` object {mode:'gather'|'render_tags'|'render_search'|'render_symbols', + per-mode fields (tags | query/query_mode | symbols/root_uuids/favor) + match_scope} that the client round-trips VERBATIM for BEHAVIOR (routing is by selection.mode, never selection_kind); the OLD flat scope.tags/query/query_mode/workflowy_search_equivalent mirrors were REMOVED. selection_kind ('gather'|'tags'|'search'|'symbols') + workflowy_search_equivalent are DERIVED from selection.mode and are DISPLAY-ONLY (footer/status-bar label). UNMOORED SIGNAL (Phase C): live_gui_sync_supported is now a TOP-LEVEL bool emitted for EVERY kind (+ live_gui_sync_skipped_reason naming why when False) -- False for a raw dump (no membership search), a descend_policy='stop_at_child_anchors' render (inexpressible as a Workflowy search), a search_too_many_variants refusal, or any lightning selection; the client surfaces the unmoored state on the yellow bar. It is DISPLAY/observability only, never a behavior driver. EVERY kind also carries the explicit CONTENT/TREE CONTRACT fields content_format ('markdown'|'raw_text') + tree_mode ('render_tree'|'root_only') so the client never guesses how to paint the one rendered string or populate the top-half list (only a lightning GATHER is raw_text/root_only today). Pure + deterministic; no I/O.
# ]
def _compose_render_scope(
    *,
    group_id: str | None,
    group_name: str | None,
    root_uuid: str,
    is_raw_dump: bool,
    root_overridden: bool,
    sort_by: str | None,
    sort_direction: str,
    since: str,
    headings_only: bool,
    lightning: dict[str, Any] | None = None,
    match_scope: str = "name_and_note",
    descend_policy: str = "all",
    search_too_many_variants: bool = False,
    focus: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Compose the server-authoritative render_scope echo (Option Y).

    FOCUS (row-as-render-primitive, Aug 2026): a FOCUSED response (a per-row
    render) echoes the ``focus`` render primitive it rendered -- a canonical
    ``{mode:'row', uuid, ancestor_path, occurrence}`` dict -- so ``render_scope``
    is a faithful, reusable description of exactly what was rendered (the
    agent-facing 'GLIMPSE what the modal is showing right now' capability).
    A FULL-DOCUMENT render passes ``focus=None`` and the echo is focusless.
    Crucially, the client's stored BASE dock spec is built from a full-document
    render (focus None), so it stays focusless; only the per-row/derived
    responses carry a non-None focus, and the client discards those echoes on
    the row path -- so this echo can never poison the persistent dock scope.

    The SINGLE ground-truth object the client adopts (and the MCP push returns)
    after a successful cache-projected render. Holds ONLY the normalized
    structured render-defining fields; the footer composes any human string
    FROM these (there is no pre-baked ``display_label`` -- string composition
    lives in the one consumer that displays it). ``kind`` distinguishes the
    four scope cells:

      * ``raw_root``       -- bare ``root_uuid`` dump, no group (the footer
                              labels it 'raw dump of <root8>' -> fixes the old
                              '(unknown group)' for a root push).
      * ``slice_override`` -- a group's tags/policy scoped to an override root.
      * ``slice``          -- a group at its own stored root.
      * ``lightning_rod``  -- a temporary Lightning Rod selection (the
                              ``lightning`` param is present; takes PRECEDENCE
                              over the raw/override flags). Emits ONE opaque
                              ``selection`` object {mode, + per-mode fields,
                              match_scope} the client round-trips VERBATIM for
                              behavior (routed by ``selection.mode``). The
                              derived ``selection_kind`` +
                              ``workflowy_search_equivalent`` are DISPLAY-ONLY;
                              ``live_gui_sync_supported=False``. NO legacy flat
                              tags/query/query_mode mirrors.

    CONTENT/TREE CONTRACT (Aug 2026): EVERY kind carries an explicit
    ``content_format`` ('markdown' | 'raw_text') and ``tree_mode``
    ('render_tree' | 'root_only') so the client NEVER guesses how to paint
    the one rendered string or populate the top-half list. Only a Lightning
    Rod GATHER is raw_text/root_only today; every node-tree render is
    markdown/render_tree.

    TRAVERSAL CONTRACT (RenderProjectionSpec refactor, Phases A + C): EVERY
    kind carries an explicit ``descend_policy`` ('all' | 'stop_at_child_
    anchors') -- the Phase-1 descent-boundary policy, ORTHOGONAL to the
    ``match_scope`` SELECTION predicate and to the Phase-2/3/4 presentation
    policy, and deliberately kept at the TOP LEVEL (never inside a Lightning
    Rod ``selection``, which is about WHAT matches, not HOW FAR to walk).
    Default 'all'. As of Phase C this is LOAD-BEARING, not inert: the modal /
    push / slice-group callers thread the real value here, and it round-trips
    through the client stored spec so Refresh + per-row re-projection reuse the
    SAME traversal. A non-default 'stop_at_child_anchors' also drives the
    unmoored signal below (it cannot be reproduced by a Workflowy search).

    UNMOORED CONTRACT (Phase C, the live_gui_sync_supported unification): EVERY
    kind carries a top-level ``live_gui_sync_supported`` bool (+ a
    ``live_gui_sync_skipped_reason`` when False) telling the client whether
    this render's shape CAN be reproduced in the live Workflowy main pane. It
    is False for a raw dump (no membership search), a
    ``descend_policy='stop_at_child_anchors'`` render (inexpressible as a
    search), a ``search_too_many_variants`` refusal, or any Lightning Rod
    selection. This is a DISPLAY/observability signal (the client surfaces the
    unmoored state on the yellow bar) and NEVER a behavior driver.
    """
    if lightning is not None:
        kind = "lightning_rod"
    elif is_raw_dump:
        kind = "raw_root"
    elif root_overridden:
        kind = "slice_override"
    else:
        kind = "slice"

    scope: dict[str, Any] = {
        "kind": kind,
        "group_id": group_id,
        "group_name": group_name,
        "root_uuid": root_uuid or None,
        "sort_by": sort_by if sort_by in ("created", "modified") else "none",
        "sort_direction": sort_direction if sort_direction in ("asc", "desc") else "asc",
        "since": since or "",
        "headings_only": bool(headings_only),
        # CONTENT/TREE CONTRACT (explicit for EVERY kind; the client never
        # guesses): content_format governs how the ONE rendered string is
        # painted ('markdown' -> marked.parse; 'raw_text' -> plain text) and
        # tree_mode governs the top-half list ('render_tree' -> server rows;
        # 'root_only' -> the single scope-root row).
        "content_format": "markdown",
        "tree_mode": "render_tree",
        # SELECTION-stage scope echo (Title vs Title+Body). Echoed for EVERY
        # kind so the client adoptRenderScope can reconstruct it and a per-row
        # / Refresh re-projection reuses the SAME membership scope. Inert for
        # raw_root (no predicate); meaningful for slice / slice_override /
        # lightning_rod. Default 'name_and_note' preserves prior behavior.
        "match_scope": match_scope if match_scope in ("name", "name_and_note") else "name_and_note",
        # TRAVERSAL policy echo (Phase-1 descent boundary), ORTHOGONAL to the
        # match_scope SELECTION predicate above and to the Phase-2/3/4
        # presentation policy. 'all' (default) = ordinary full descent;
        # 'stop_at_child_anchors' = emit a child anchor as a visible leaf but
        # do not recurse into it. Echoed for EVERY kind so the client
        # adoptRenderScope + per-row/Refresh re-projection reuse the SAME
        # traversal, and so the object round-trips (Phase A of the
        # RenderProjectionSpec refactor). It lives at the TOP LEVEL of the
        # scope, deliberately NEVER inside the lightning `selection` (that is
        # about WHAT matches; this is about HOW FAR to walk). Today every
        # cache-projected MODAL render uses 'all' (the raw-dump-with-boundary
        # feature currently lives only on the content-return GLIMPSE path,
        # which composes no render_scope); a non-default value flows here once
        # the push/modal callers thread it in a later phase.
        "descend_policy": descend_policy if descend_policy in ("all", "stop_at_child_anchors") else "all",
        # FOCUS echo (row-as-render-primitive, Aug 2026): the ONE render
        # primitive naming WHICH row of the projected document was rendered in
        # the bottom pane. A FULL-DOCUMENT render passes focus=None and this is
        # None (the top-half tree + the whole-document bottom render). A per-row
        # (focused) render passes the canonical {mode:'row', uuid,
        # ancestor_path, occurrence} dict, so render_scope faithfully +
        # reusably describes exactly what was rendered -- the agent-facing
        # 'GLIMPSE what the modal is showing right now' capability. Canonicalized
        # here (defensively) so a malformed focus degrades to None (whole doc)
        # rather than emitting a junk handle. Echoed for EVERY kind. This does
        # NOT poison the persistent BASE dock scope: the client builds that from
        # a full-document render (focus None); only per-row/derived responses
        # carry a non-None focus and the client discards those echoes on the
        # row path.
        "focus": _canonicalize_focus(focus),
    }
    # ── UNMOORED SIGNAL (top-level, ALWAYS emitted) ──────────────────────────
    # live_gui_sync_supported tells the CLIENT whether this render's shape CAN
    # be reproduced in the live Workflowy main pane via a WF.search + the
    # expand/collapse watcher. It is False whenever the render is DELIBERATELY
    # UNMOORED from what Workflowy's own search box can express:
    #   * a raw_root RAW DUMP has no membership tags -> no search to issue;
    #   * descend_policy='stop_at_child_anchors' cannot be expressed as a
    #     Workflowy search (there is no 'search but stop at child anchors'
    #     operator), so the cache render is canonical and the pane is NOT
    #     reshaped;
    #   * search_too_many_variants: the membership search would exceed
    #     Workflowy's wildcard-less term cap (the pre-existing too-many-variants
    #     case, now folded into this ONE signal);
    #   * a Lightning Rod selection is always unmoored (set again in the
    #     lightning branch below for belt-and-suspenders).
    # The render itself is ALWAYS complete + correct; this flag is purely about
    # whether the LIVE PANE can be synced, so the client can indicate the
    # unmoored state (yellow bar) instead of silently doing nothing. It is a
    # DISPLAY/observability signal, never a behavior driver. The paired
    # live_gui_sync_skipped_reason names WHY (for the client's message); it is
    # None/absent when sync IS supported.
    _dp = descend_policy if descend_policy in ("all", "stop_at_child_anchors") else "all"
    _sync_reason: str | None = None
    if lightning is not None:
        _sync_reason = "lightning"
    elif search_too_many_variants:
        _sync_reason = "too_many_variants"
    elif _dp == "stop_at_child_anchors":
        _sync_reason = "descend_policy"
    elif is_raw_dump:
        _sync_reason = "raw_dump"
    scope["live_gui_sync_supported"] = _sync_reason is None
    if _sync_reason is not None:
        scope["live_gui_sync_skipped_reason"] = _sync_reason
    if lightning is not None:
        # ONE OPAQUE `selection` HANDLE (Aug 2026, the (B) opaque-selection
        # refactor -- NO LEGACY MIRRORS). The server emits a single canonical
        # `selection` object; the CLIENT round-trips it VERBATIM for BEHAVIOR
        # (adoptRenderScope stores scope.selection into dockedSliceContext.
        # lightning; the per-row / Refresh frames forward it unchanged) and
        # only the STATUS-BAR inspects selection.mode for a human DISPLAY
        # label. Routing is by selection.mode, never selection_kind. The old
        # flat scope.tags / scope.query / scope.query_mode /
        # workflowy_search_equivalent mirrors were REMOVED -- one shape, one
        # source of truth, so a new selection kind (render_symbols) does not
        # force edits across five client/server field-echo sites.
        #
        # `lightning` is the caller-supplied, mode-shaped selection dict:
        #   * gather        : {mode:'gather'}
        #   * render_tags   : {mode:'render_tags', tags:[...]}
        #   * render_search : {mode:'render_search', query, query_mode}
        #   * render_symbols: {mode:'render_symbols', symbols:[...],
        #                      root_uuids:[...], favor}
        # plus an optional match_scope on every mode. We normalize it into the
        # canonical `selection` echo and derive the display-only selection_kind
        # + the content/tree contract from selection.mode.
        mode = str(lightning.get("mode") or "").strip().lower()
        # match_scope: prefer the value carried INSIDE the selection (the
        # lightning callers set it there); else the top-level param.
        _lms = str(lightning.get("match_scope") or "").strip().lower()
        if _lms not in ("name", "name_and_note"):
            _lms = scope["match_scope"]
        selection: dict[str, Any] = {"mode": mode, "match_scope": _lms}
        if mode == "render_tags":
            selection["tags"] = [str(t) for t in (lightning.get("tags") or [])]
        elif mode == "render_search":
            selection["query"] = str(lightning.get("query") or "")
            selection["query_mode"] = str(lightning.get("query_mode") or "smart")
        elif mode == "render_symbols":
            selection["symbols"] = [str(s) for s in (lightning.get("symbols") or [])]
            selection["root_uuids"] = [str(r) for r in (lightning.get("root_uuids") or [])]
            selection["favor"] = str(lightning.get("favor") or "uuid")
        # THE opaque behavioral handle (client stores + echoes verbatim).
        scope["selection"] = selection
        # match_scope mirrors the selection's (kept at top level too so the
        # non-lightning consumers read it uniformly).
        scope["match_scope"] = _lms
        # DISPLAY-ONLY derived summary of selection.mode (readability /
        # classification). Authoritative routing is selection.mode; this is
        # for the footer/status-bar label ONLY and must never drive behavior.
        _kind_by_mode = {
            "gather": "gather",
            "render_tags": "tags",
            "render_search": "search",
            "render_symbols": "symbols",
        }
        scope["selection_kind"] = _kind_by_mode.get(mode, "")
        # A render_tags selection is the one whose live-GUI search box could
        # reproduce the slice (family tag search); the others are not.
        scope["workflowy_search_equivalent"] = (mode == "render_tags")
        # Lightning Rod is always unmoored -- no live-GUI-sync watcher. (Also
        # set uniformly at the top level above; re-asserted here so the
        # lightning branch is self-contained.)
        scope["live_gui_sync_supported"] = False
        scope["live_gui_sync_skipped_reason"] = "lightning"
        if mode == "gather":
            # A gather renders a TAG SET (raw-text outline), not a node tree:
            # the one raw_text/root_only cell today.
            scope["content_format"] = "raw_text"
            scope["tree_mode"] = "root_only"
    return scope


# @beacon[
#   id=slice-groups@compose-render-scope-from-spec,
#   slice_labels=f8-expand,nexus--md-preview,ra-websocket,nexus--glimpse-extension,core-v1-keep,
#   kind=ast,
#   comment=Phase-E1 SPEC-AWARE BRIDGE to the ONE render_scope composer. Given a RESOLVED RenderProjectionSpec (kind/root/group already canonicalized by the caller's resolution step -- NOT the raw incoming spec), DELEGATE to _compose_render_scope by unpacking exactly the scalar params it already takes (Option A, Dan-decided: delegate, do NOT reimplement from spec.to_render_scope_fields(), so there stays ONE render_scope-assembly implementation and this never becomes a second scope factory / caller-side fabrication site). The is_raw_dump / root_overridden booleans the scalar composer wants are read straight off the spec's kind-derived properties (spec.is_raw_dump / spec.root_overridden), and sort_by is passed via spec.sort_by_internal() (the ONE wire-'none'<->internal-None translation). search_too_many_variants is a POST-RENDER fact (not a spec input field, per invariant 5) so it is threaded as an explicit kwarg here, exactly as the scalar composer already accepts it. This is the E1 seam that lets every downstream server call site (modal handler E3, content-return GLIMPSE paths E4, push frame E5) compose render_scope FROM the same spec it projected from, instead of from a parallel bag of locals -- the two-parallel-assembly-points seam Phase E removes. Pure + deterministic; no I/O.
# ]
def _compose_render_scope_from_spec(
    spec: RenderProjectionSpec,
    *,
    search_too_many_variants: bool = False,
) -> dict[str, Any]:
    """Compose ``render_scope`` from a RESOLVED :class:`RenderProjectionSpec`.

    The Phase-E1 bridge: the SINGLE adapter that lets a server render origin
    derive its ``render_scope`` echo from the ONE normalized spec object it
    also projected from, instead of from a parallel bag of scattered locals.
    It DELEGATES to :func:`_compose_render_scope` (it does NOT reimplement the
    echo from :meth:`RenderProjectionSpec.to_render_scope_fields`), so there
    stays exactly ONE render_scope-assembly implementation and this never
    becomes a second, drift-prone scope factory.

    ``spec`` MUST be the RESOLVED spec (canonical ``group_id``/``group_name``
    and the resolved ``root_uuid`` already filled in via ``with_overrides``),
    because ``render_scope`` echoes the RESOLVED scope (invariant 4).

    ``search_too_many_variants`` is a POST-RENDER fact (invariant 5: it is not
    a spec INPUT field), so it is threaded here as an explicit keyword exactly
    as the scalar composer already accepts it.

    ``focus`` IS a first-class spec field (the row-as-render-primitive), so it
    flows through here straight off the RESOLVED spec -- a focused render's
    echo faithfully carries the focus it rendered, a full-document render's is
    None. (It is emitted for EVERY kind by the scalar composer.)
    """
    return _compose_render_scope(
        group_id=spec.group_id,
        group_name=spec.group_name,
        root_uuid=spec.root_uuid or "",
        is_raw_dump=spec.is_raw_dump,
        root_overridden=spec.root_overridden,
        sort_by=spec.sort_by_internal(),
        sort_direction=spec.sort_direction,
        since=spec.since,
        headings_only=spec.headings_only,
        lightning=spec.lightning,
        match_scope=spec.match_scope,
        descend_policy=spec.descend_policy,
        search_too_many_variants=search_too_many_variants,
        focus=spec.focus,
    )


# @beacon[
#   id=slice-groups@_cache_root_resolution_error,
#   slice_labels=f8-expand,nexus--glimpse-extension,nexus--md-preview,core-v1-keep,
#   kind=ast,
#   comment=PURE formatter for the ambiguous/missing error ENVELOPE returned by the cache-projection root_uuid resolution sites (the bare-root RAW-DUMP GLIMPSE, the slice-group override root, the push scope root, and Lightning Rod). Given a resolve_uuid_like_node_handle result that did NOT resolve (candidates present => ambiguous; else => missing), returns the standard {success:False, error, [candidates/matched_prefix_len/truncated], **extra} dict -- so the several sites can't DRIFT on the field set. Deliberately NOT a resolver wrapper: each caller still calls resolve_uuid_like_node_handle inline and keeps its own control flow (plain return vs await _reply) and its own error WORDING (via display/label); this only unifies the payload SHAPE. Returns None when the handle actually resolved (caller should not call it then). Pure; no I/O.
# ]
def _cache_root_resolution_error(
    handle: dict[str, Any],
    *,
    display: str,
    label: str = "root_uuid",
    extra: dict[str, Any] | None = None,
) -> dict[str, Any] | None:
    """Standard error envelope for a failed cache root_uuid resolution.

    ``handle`` is a :func:`resolve_uuid_like_node_handle` result. When it
    carries ``candidates`` the resolution was AMBIGUOUS (prefix matched >1
    node); otherwise it is MISSING (no exact hit, no prefix match). ``display``
    is the raw value to show the caller (each site keeps its own wording, e.g.
    ``root_uuid`` vs ``root_uuid override``), ``label`` names the field, and
    ``extra`` is merged in (e.g. ``group_id`` / ``group_name`` on the
    slice-group override + push paths). Returns the ``{success: False, ...}``
    dict, or ``None`` if ``handle`` actually resolved (a programming error at
    the call site -- the caller should have used ``resolved_uuid``).
    """
    if handle.get("resolved_uuid"):
        return None
    base: dict[str, Any] = {"success": False}
    if handle.get("candidates"):
        base["error"] = (
            f"{label} {display!r} did not resolve exactly, but its prefix "
            "matches multiple nodes -- did you mean one of these? Retry with "
            "an exact UUID."
        )
        base["candidates"] = handle["candidates"]
        base["matched_prefix_len"] = handle.get("matched_prefix_len")
        base["truncated"] = handle.get("truncated", 0)
    else:
        base["error"] = (
            f"{label} {display!r} is not present in the /nodes-export cache "
            "(and no prefix match was found). It may be mistyped, or the cache "
            "may be stale -- call workflowy_refresh_nodes_export_cache and retry."
        )
    if extra:
        base.update(extra)
    return base


# @beacon[
#   id=auto-beacon@_handle_render_slice_modal-tdq1,
#   role=_handle_render_slice_modal,
#   slice_labels=f8-expand,nexus--md-preview,
#   kind=ast,
#   comment=ONE handler for every cache-projected docked-modal render + per-row re-render. Resolves the FOUR-cell scope truth table -- slice (group_id), slice_override (group_id+root_uuid), raw_root (root_uuid only), lightning_rod (lightning{mode,...}; group-less; Phase-1-only via member_predicate at the ONE projection point). Lightning modes: gather (short-circuits to the render_tags_outline raw-text seam), render_tags{tags}, render_search{query,query_mode} -- these three scope via a single frame root_uuid and do NO config read; and render_symbols{symbols,root_uuids,favor} -- the DYNAMIC TAG-FREE BEACON SLICE, which roots via its own root_uuids (projection root = their LCA), does ONE nested get_slice_group_config read for the absolute global-suppression filter, and resolves via the SHARED _project_render_symbols_from_cache (the SAME core the MCP-return lightning_rod path uses, so resolution can't drift), appending its unresolved/ambiguous report to row-0/full-document only + a structured resolution_report reply field. All four modes emit ONE opaque `selection` object into the render_scope (routed by selection.mode; no flat mirrors). Then runs the SHARED projection/sort/since/rows/snapshot-vs-single machinery and echoes the server-authoritative render_scope from _compose_render_scope.
# ]
async def _handle_render_slice_modal(data: dict[str, Any], websocket) -> None:
    """Compose a slice group's docked-modal view from the CACHE (Apply slice).

    Tier-1 of the Slice Group "Apply" feature (SPEC v1). Unlike
    ``_handle_render_markdown_modal`` (which composes from the browser's
    VISIBLE DOM tree and therefore inherits Workflowy virtualization +
    the scroll-to-bottom warning), this handler sources the render from the
    /nodes-export CACHE: it projects the slice group's membership subtree,
    applies the F8 expansion plan, and composes the Markdown STRING through
    the SAME shared composer (``_build_markdown_preview_from_tree``) the
    live-DOM modal uses. The result is COMPLETE BY CONSTRUCTION (nothing is
    virtualized away), so the dock shows the full, correct slice with no
    scrolling, no F8, and no Refresh dance.

    Flow (mirrors ``_handle_f8_expansion_plan`` / ``_handle_compile_slice_search``):
      1. The browser's "Apply slice" button mints a client-side ``request_id``
         and sends ``render_slice_modal`` with its own ``endpoint_id`` and
         the ``group_id`` to render (+ optional ``sort_by``/``sort_direction``
         forwarded from the dock's sort widget).
      2. The broker routes this browser-initiated correlated request to the
         PRIMARY WORKER (this server) and records origin=tab for the reply.
      3. THIS handler does a NESTED Direction-A ``get_slice_group_config``
         read back to the ORIGINATING tab to get the live slice-group +
         postfix config (single settings reader; no client-side policy).
      4. Resolve the requested group (by group_id; fall back to the active
         group), then run the SHARED cache-projection funnel
         ``project_slice_final_subtree`` (Phase 1 membership -> Phase 2 plan ->
         Phase 3 collapse/expand apply -> Phase 4 render-only zombie prune) --
         the SAME funnel ``_glimpse_slice_group_from_cache`` uses -> then
         ``_build_markdown_preview_from_tree``.
      5. Reply ``render_slice_modal_result`` (echoing request_id) so the
         broker routes it back to ONLY the originating tab; the dock renders
         the returned Markdown string and suppresses its scroll warning
         (``cache_sourced=true``).

    LIGHTNING ROD (Aug 2026): the frame may instead carry a ``lightning``
    scope -- the 4th scope cell, group-less by definition, Phase-1-only
    (plan=None) with the mode's member_predicate injected at the one
    projection point below, EMPTY live-GUI-sync bundle (no watcher). It emits
    ONE opaque ``selection`` object into the render_scope (routed by
    ``selection.mode``; no flat tags/query mirrors). The modes:
      * ``gather`` (root_uuid REQUIRED) short-circuits to the tag-outline
        serializer (render_tags_outline) with content_format='raw_text' +
        tree_mode='root_only' -- the documented intentional serialization seam
        (see _lightning_rod_from_cache).
      * ``render_tags`` {tags} / ``render_search`` {query, query_mode}
        (root_uuid REQUIRED) build their predicate and do NO config read.
      * ``render_symbols`` {symbols, root_uuids, favor} -- the DYNAMIC TAG-FREE
        BEACON SLICE. It does NOT use a top-level frame root_uuid; it roots via
        its own ``root_uuids`` (projection root = their LCA). It is the ONE
        lightning mode that DOES a config read: a nested get_slice_group_config
        for the absolute global-suppression list (part of RESOLUTION
        semantics), mirroring the slice cell's nested read. Resolution flows
        through the SHARED _project_render_symbols_from_cache (the SAME core
        the MCP-return lightning_rod path uses), and the unresolved/ambiguous
        report is appended to the row-0/full-document markdown only, plus a
        structured resolution_report reply field.

    DEADLOCK NOTE: like its two sibling handlers, this MUST be dispatched as a
    task (see websocket_handler), never awaited inline, because step 3 awaits
    a frame that the websocket_handler pump must read+enqueue.
    """
    request_id = data.get("request_id")
    endpoint_id = data.get("endpoint_id")
    # The frame carries the WHOLE request as ONE nested `render_spec` blob (the
    # sole scope/view contract on the wire); only the transport envelope
    # (action / request_id / endpoint_id / row / max_prerender_chars) is flat.
    # normalize_from_modal_frame deserializes the blob through the ONE
    # normalizer, which encodes the (group_id, root_uuid, lightning) -> kind
    # truth table this handler routes on. This is the UNRESOLVED spec
    # (slice_group name / root prefix not yet canonicalized); scope RESOLUTION
    # below produces the canonical group id/name + resolved root_uuid, folded
    # in via with_overrides to make the RESOLVED render_spec that composes
    # render_scope (invariant 4: the echo is of the RESOLVED scope). EVERY
    # view-knob scalar the projection reads (match_scope / descend_policy /
    # sort / since / headings_only) is DERIVED FROM this ONE spec -- a single
    # authoritative parse, no parallel flat read.
    incoming_spec = RenderProjectionSpec.normalize_from_modal_frame(data)
    # SERVER-SIDE SCOPE cells (the (group_id, root_uuid) truth table -- SAME as
    # the GLIMPSE tool), read off the ONE spec:
    #   * group_id ONLY          -> slice at the group's stored default root.
    #   * group_id + frame_root   -> slice using the group's tags/policy but
    #                                SCOPED TO frame_root (override root).
    #   * frame_root ONLY         -> RAW DUMP of that subtree (member_all=True;
    #                                NO tags, NO Phase 2/3/4, NO plan) -- the
    #                                zero-token 'show me this anchor' push.
    #   * lightning present       -> the 4th (group-less) cell; Phase-1-only
    #                                with the mode's member_predicate injected
    #                                at the one projection point below (gather
    #                                short-circuits to render_tags_outline).
    # The single projection block below routes each cell; the raw-dump and
    # lightning cells leave plan=None so ALL slice-only outputs emit EMPTY (no
    # slice-presentation policy) and the client's live-GUI-sync watcher cleanly
    # skips (empty search string = its documented 'no sync' path).
    group_id = incoming_spec.group_id
    frame_root_uuid = str(incoming_spec.root_uuid or "").strip()
    lightning_req = (
        incoming_spec.lightning if isinstance(incoming_spec.lightning, dict) else None
    )
    is_lightning = lightning_req is not None
    is_raw_dump = bool(frame_root_uuid) and not group_id and not is_lightning
    # SELECTION-stage scope knob (title-only vs title+body). For a LIGHTNING
    # request it rides INSIDE the opaque `lightning` selection (read it from
    # there when present); otherwise it is the spec's top-level match_scope.
    # Fail-safe to 'name_and_note' on any unrecognized value. Threaded into the
    # ONE membership predicate / harvest for every cell that has a predicate
    # (slice + all three lightning modes); the raw-dump cell has no predicate
    # and ignores it. It NEVER touches the Phase-2 --expand/--suppress/
    # --deprecated plan (orthogonal OPERATION policy).
    if is_lightning and isinstance(lightning_req, dict) and lightning_req.get("match_scope"):
        _ms_raw = lightning_req.get("match_scope")
    else:
        _ms_raw = incoming_spec.match_scope
    match_scope = str(_ms_raw or "name_and_note").strip().lower()
    if match_scope not in ("name", "name_and_note"):
        match_scope = "name_and_note"
    incoming_spec = incoming_spec.with_overrides(match_scope=match_scope)
    # Derive the descend-policy scalar the projection + boundary predicate use
    # FROM the one spec (normalizer already validated/coerced it to the
    # canonical vocabulary), instead of a second independent parse of the frame.
    _descend_policy = incoming_spec.descend_policy
    boundary_predicate = None
    # PER-ROW MODE (Dan, July 2026; row-as-render-primitive migration, Aug 2026):
    # a focused render targets ONE row's option-Y view (the modal-root->N
    # breadcrumb + N's subtree) instead of the full document. Its identity is
    # the render PRIMITIVE incoming_spec.focus (a {mode:'row', uuid,
    # ancestor_path, occurrence} dict inside the ONE opaque render_spec blob),
    # so a focused render round-trips + is reusable exactly like every other
    # scope/view knob. ONE projection path, two render outputs -- no duplicated
    # resolve/project block (Addendum 2 Decision 1). This holds across ALL scope
    # cells (a raw-dump / slice / override / lightning focused render
    # re-projects the SAME subtree and selects the same occurrence triple).
    #
    # SOURCE = incoming_spec.focus (the blob), FULL STOP. There is DELIBERATELY
    # NO flat `data.get("row")` fallback: the render_spec blob is the sole
    # scope/view contract on the wire, the client always sends focus inside it,
    # and deploy is atomic (server + client + tests ship together), so a client
    # that sends a flat `row` cannot exist. A fallback would only reintroduce a
    # second, drift-prone way for a row to enter the system -- exactly what this
    # migration removes. The action name still selects the per-row REPLY
    # (render_slice_row_result) so the client's pending-promise routing is
    # unchanged.
    focus = incoming_spec.focus
    # PHASE 1 MULTI-SELECT (ap:MULTISEL): a mode='rows' focus is a FULL-DOCUMENT
    # minimal-covering-subtree render, NOT a per-row option-Y view. Only a
    # single-row (mode='row') focus drives the per-row is_row_mode path below.
    # row_target therefore captures ONLY a single-row focus; a rows-focus is
    # carried separately (_multi_focus) and rendered by the full-document
    # branch (which materializes the covering subtree from incoming_spec.focus).
    _is_rows_focus = (
        isinstance(focus, dict) and str(focus.get("mode") or "") == "rows"
    )
    _multi_focus = focus if _is_rows_focus else None
    row_target = focus if (isinstance(focus, dict) and not _is_rows_focus) else None
    # is_row_mode is SINGLE-ROW only. A render_slice_row action with a rows
    # focus (should not happen -- the client sends multi-select on the
    # full-document render_slice_modal action) still falls to the
    # full-document branch, which honors the rows focus.
    is_row_mode = (
        (data.get("action") == "render_slice_row" and not _is_rows_focus)
        or row_target is not None
    )
    result_action = (
        "render_slice_row_result" if is_row_mode else "render_slice_modal_result"
    )

    # ⛔ LOUD-FAIL ON FOCUS INTENT-LOSS (ap:MULTISEL / Dan's hard requirement).
    # If the client sent a NON-EMPTY focus (a single row, or a rows list with
    # at least one usable row) but it COLLAPSED to None during canonicalize
    # (e.g. a rows list that lost every row), we must NOT silently render the
    # whole document -- that would dump the entire (possibly multi-megabyte)
    # modal root into the reply on what is really a failed selection. Reply
    # with the SAME slice_row_stale contract the per-row exact-or-error path
    # uses, so the client shows an error toast instead of a giant render.
    _raw_frame_focus = (
        (data.get("render_spec") or {}).get("focus")
        if isinstance(data.get("render_spec"), dict) else None
    )
    _raw_focus_intended = False
    if isinstance(_raw_frame_focus, dict):
        _rfmode = str(_raw_frame_focus.get("mode") or "row").strip().lower()
        if _rfmode == "rows":
            _raw_focus_intended = bool([
                r for r in (_raw_frame_focus.get("rows") or [])
                if isinstance(r, dict) and (r or {}).get("uuid")
            ])
        else:
            _raw_focus_intended = bool(str(_raw_frame_focus.get("uuid") or "").strip())
    if _raw_focus_intended and focus is None:
        _stale_reply = {
            "action": result_action,
            "request_id": data.get("request_id"),
            "success": True,
            "slice_row_stale": True,
            "focus_intent_lost": True,
            "error": (
                "The selected node(s) could not be resolved, so the render was "
                "aborted rather than showing the entire document. Re-select in "
                "the modal and try again (or refresh the nodes cache if "
                "Workflowy was edited since the last refresh)."
            ),
            "markdown": "",
        }
        try:
            await websocket.send(json.dumps(_stale_reply))
        except Exception:  # noqa: BLE001
            pass
        return

    async def _reply(payload: dict[str, Any]) -> None:
        payload.setdefault("action", result_action)
        if request_id is not None:
            payload["request_id"] = request_id
        try:
            await websocket.send(json.dumps(payload))
        except Exception:
            pass

    if request_id is None:
        # Without a correlation id the reply cannot route back to the tab.
        log_event(
            "render_slice_modal received with no request_id; dropping.",
            "WS_HANDLER",
        )
        return

    # Sort + headings-only view knobs, DERIVED FROM the one incoming_spec
    # (Phase E3) rather than re-parsed from the frame. The frame normalizer
    # applies the IDENTICAL defensive coercion the GLIMPSE markdown path and
    # _glimpse_slice_group_from_cache use: sort_by_internal() gives the
    # None-or-'created'/'modified' internal form (wire 'none' -> None),
    # sort_direction is coerced to asc/desc, headings_only to bool. So this is
    # byte-for-byte the previous local parse, now sourced from the single spec.
    sort_by = incoming_spec.sort_by_internal()
    sort_direction = incoming_spec.sort_direction
    headings_only = incoming_spec.headings_only

    # `since` RECENT-TAIL FILTER (optional, from the dock ribbon `since` field).
    # The SLICE source supports BOTH forms of the SAME `since` the GLIMPSE tool
    # exposes, sharing the one pure module (glimpse_since_policy):
    #   * Form A -- a duration WINDOW ('1w'/'3d'/...). Pivot = data leading edge
    #     minus the window (identical to the GLIMPSE + DOM-modal paths).
    #   * Form B -- 'curated' (the self-maintaining curation cursor). VALID HERE
    #     because a slice group's tag set defines what 'curated' means; the
    #     pivot is the branch-date of the most-recent curated node under the
    #     group's root. (This is the form that is a loud error on the DOM path.)
    # HARD RULE (both forms): `since` REQUIRES an active created/modified sort
    # (the pivot is a branch-date). since-without-sort is a structured error so
    # the client paints the yellow ribbon and refuses -- never a silent no-op.
    # The pivot itself is computed AFTER Phase 3 + the sort, just before the
    # prune, so it operates on the final ordered forest (see below).
    # SLICE-source fail-fast guard. Consults the SHARED classifier
    # _classify_since_token (the SAME rule set apply_since_to_forest uses) so
    # form-detection lives in ONE place; the actual prune is delegated to that
    # orchestrator below (after Phase 3 + the sort). The SLICE source supports
    # ALL THREE forms: item-count ('last N', NO sort), time WINDOW (needs a
    # sort), and 'curated' (VALID here -- the slice group's tags define the
    # curation high-water mark; also needs a sort). since_is_curated drives the
    # (expensive) curated-pivot computation below, injected as curated_pivot_ts.
    # `since` is a VIEW knob carried in the ONE incoming_spec (blob-sourced),
    # not a flat frame field.
    _raw_since = incoming_spec.since
    since = str(_raw_since).strip() if _raw_since else ""
    since_is_curated = since.lower() == "curated"
    if since:
        _slice_since_cls = _classify_since_token(since)
        if _slice_since_cls["error"]:
            await _reply({
                "success": False,
                "error": _slice_since_cls["error"],
                "since_error": "since_parse_failed",
            })
            return
        if _slice_since_cls.get("requires_slice_group") and (is_lightning or is_raw_dump):
            # since='curated' needs a slice group's tag set to define what
            # "curated" means. A Lightning Rod has no persisted slice tags, and
            # a raw-root dump is unconditional (no membership predicate), so both
            # must fail loudly rather than degrade to the misleading
            # "nothing curated yet -> whole subtree" no-op.
            await _reply({
                "success": False,
                "error": (
                    "since='curated' requires a slice group -- it is "
                    "meaningless for a raw root dump or Lightning Rod. Use a "
                    "slice_group with since='curated', a time window (e.g. "
                    "'1w'), or an item count ('last 20') instead."
                ),
                "since_error": "since_curated_requires_slice_group",
            })
            return
        if _slice_since_cls["requires_sort"] and sort_by not in ("created", "modified"):
            await _reply({
                "success": False,
                "error": (
                    "`since` requires an active Created or Modified sort (the "
                    "pivot is a branch date). Pick a sort, use an item count "
                    "('last N', which needs no sort), or clear `since`."
                ),
                "since_error": "since_requires_sort",
            })
            return

    try:
        client = get_client()

        # -- SCOPE RESOLUTION (the (group_id, root_uuid) truth table) --------
        # Fills, for EITHER cell: chosen (group dict | None), root_uuid (the
        # actual projection root), active_prefixes, the postfix config, and --
        # via the single projection below -- final_subtree/plan/prune_meta.
        # RAW-DUMP cell (frame_root_uuid, no group_id): NO config read, NO
        # group, member_all=True, plan=None. SLICE cell (group_id, ± override
        # root): the existing config-read + group-resolution, with
        # frame_root_uuid overriding the group's default root when present.
        chosen: dict[str, Any] | None = None
        active_prefixes: list[str] = []
        auto_expand_postfix = DEFAULT_AUTO_EXPAND_POSTFIX
        suppress_postfix = DEFAULT_SUPPRESS_POSTFIX
        deprecated_postfix = DEFAULT_DEPRECATED_POSTFIX
        global_never_expand: list[str] = []
        root_uuid = ""

        if not is_raw_dump and not is_lightning:
            ws_conn, ws_queue = get_ws_connection()
            if not (ws_conn and ws_queue):
                await _reply({
                    "success": False,
                    "error": (
                        "No live Workflowy tab connected; cannot read slice-group "
                        "config to render the slice."
                    ),
                })
                return

            # Nested Direction-A read, targeted at the ORIGINATING tab so we get
            # the freshest in-memory settings (same pattern as the F8 handler).
            reply = await client._ws_request_response(
                "get_slice_group_config",
                ws_connection=ws_conn,
                ws_queue=ws_queue,
                target_tab=str(endpoint_id) if endpoint_id else None,
                tab_optional=not bool(endpoint_id),
                timeout_s=15.0,
            )

            groups = reply.get("expand_groups") or []
            active_group_id = reply.get("active_group")
            auto_expand_postfix = str(reply.get("f8_postfix_auto_expand") or DEFAULT_AUTO_EXPAND_POSTFIX)
            suppress_postfix = str(reply.get("f8_postfix_suppress") or DEFAULT_SUPPRESS_POSTFIX)
            deprecated_postfix = str(reply.get("f8_postfix_deprecated") or DEFAULT_DEPRECATED_POSTFIX)
            global_never_expand = reply.get("f8_global_never_expand_tags")
            if not isinstance(global_never_expand, list):
                global_never_expand = []

            # Resolve the requested group by id; fall back to the active group,
            # then the first group (same resolution order as the copy button).
            if isinstance(groups, list) and groups:
                if group_id:
                    chosen = next(
                        (g for g in groups if isinstance(g, dict) and g.get("id") == group_id),
                        None,
                    )
                if chosen is None and active_group_id:
                    chosen = next(
                        (g for g in groups if isinstance(g, dict) and g.get("id") == active_group_id),
                        None,
                    )
                if chosen is None:
                    chosen = groups[0] if isinstance(groups[0], dict) else None

            if not isinstance(chosen, dict):
                await _reply({
                    "success": False,
                    "error": "No slice group available to render.",
                })
                return

            root_uuid = str(chosen.get("root_uuid") or "").strip()
            if not root_uuid:
                await _reply({
                    "success": False,
                    "error": (
                        f"Slice group {chosen.get('name')!r} has no Root UUID, so it "
                        "cannot scope a server-side slice render. Set its Root UUID "
                        "(update_slice_group) and retry."
                    ),
                    "group_id": chosen.get("id"),
                    "group_name": chosen.get("name"),
                })
                return

            prefixes = chosen.get("prefixes") or []
            active_prefixes = [str(p).lstrip("#").strip() for p in prefixes if str(p).strip()]
            if not active_prefixes:
                await _reply({
                    "success": False,
                    "error": (
                        f"Slice group {chosen.get('name')!r} has no tag prefixes, so the "
                        "slice would be empty. Add prefixes (update_slice_group) and retry."
                    ),
                    "group_id": chosen.get("id"),
                    "group_name": chosen.get("name"),
                })
                return

        # -- LIGHTNING ROD validation + predicate (4th scope cell) -----------
        # Group-less by definition. The predicate is the ONE divergence from
        # the raw-dump cell (injected at the single projection point below);
        # everything downstream (sort, since, rows, snapshot/single threshold,
        # per-row option-Y renders, exact-or-stale) is the SAME code, not
        # parallel code.
        #
        # ROOTING differs by mode:
        #   * gather / render_tags / render_search -> a SINGLE `frame_root_uuid`
        #     (the modal's current root) scopes the walk.
        #   * render_symbols -> the root(s) live INSIDE the selection
        #     (`root_uuids`, single or list); the projection root is their LCA,
        #     computed by the SHARED _project_render_symbols_from_cache. So
        #     render_symbols does NOT require a top-level frame_root_uuid.
        # `_lightning_selection_echo` is the mode-shaped opaque selection dict
        # forwarded to _compose_render_scope (ONE shape; no flat mirrors).
        # `_symbols_report_md` / `_symbols_resolution_report` are captured for
        # render_symbols so the FULL-DOCUMENT reply (row 0) can append the
        # in-band report + surface the structured resolution_report; per-row
        # replies deliberately omit them (row-0-only, per the report-placement
        # decision).
        lightning_mode = ""
        lightning_tags: list[str] = []
        lightning_query = ""
        lightning_query_mode = "smart"
        member_predicate = None
        _lightning_selection_echo: dict[str, Any] | None = None
        _symbols_report_md: str = ""
        _symbols_resolution_report: dict[str, Any] | None = None
        # Build the cache map the Phase-1 subtree builder consumes (flat node
        # list keyed by id; each node carries parent_id/priority). Needed by
        # BOTH cells (the raw dump's member_all projection + the slice funnel)
        # AND by the render_symbols resolver below, so build it up front.
        all_nodes = client._get_nodes_export_cache_nodes() or []
        cache_by_id: dict[str, dict[str, Any]] = {
            str(n["id"]): n for n in all_nodes if isinstance(n, dict) and n.get("id")
        }
        if is_lightning:
            if group_id:
                await _reply({
                    "success": False,
                    "error": (
                        "Lightning Rod is group-less by definition; do not "
                        "combine `lightning` with group_id."
                    ),
                })
                return
            lightning_mode = str(lightning_req.get("mode") or "").strip().lower()
            if lightning_mode not in ("gather", "render_tags", "render_search", "render_symbols"):
                await _reply({
                    "success": False,
                    "error": (
                        f"Unknown Lightning Rod mode {lightning_mode!r}; use "
                        "'gather', 'render_tags', 'render_search', or "
                        "'render_symbols'."
                    ),
                })
                return
            # render_symbols roots itself via `root_uuids` (inside the
            # selection); every OTHER lightning mode needs the modal's current
            # root as a single frame_root_uuid.
            if lightning_mode != "render_symbols" and not frame_root_uuid:
                await _reply({
                    "success": False,
                    "error": (
                        "Lightning Rod requires root_uuid (the modal's current "
                        "root). Select a node to display in the modal first."
                    ),
                })
                return
            if lightning_mode == "render_tags":
                # Echo the MCP tool's validation verbatim (no '#'-strip here:
                # build_tag_predicate normalizes, with-or-without-#).
                lightning_tags = [
                    str(t) for t in (lightning_req.get("tags") or []) if str(t).strip()
                ]
                if not lightning_tags:
                    await _reply({
                        "success": False,
                        "error": "render_tags requires a non-empty `tags` list.",
                    })
                    return
                member_predicate = build_tag_predicate(lightning_tags, match_scope=match_scope)
                _lightning_selection_echo = {
                    "mode": "render_tags",
                    "tags": lightning_tags,
                    "match_scope": match_scope,
                }
            elif lightning_mode == "render_search":
                lightning_query = str(lightning_req.get("query") or "")
                lightning_query_mode = str(
                    lightning_req.get("query_mode") or "smart"
                ).strip().lower()
                if not lightning_query.strip():
                    await _reply({
                        "success": False,
                        "error": "render_search requires a non-empty `query` string.",
                    })
                    return
                try:
                    member_predicate = build_search_predicate(
                        lightning_query,
                        query_mode=lightning_query_mode,
                        match_scope=match_scope,
                    )
                except LightningRodQueryError as e:
                    # Malformed query -> LOUD structured error (never a silent
                    # empty slice) -- same contract as the MCP tool.
                    await _reply({
                        "success": False,
                        "error": str(e),
                        "error_type": "lightning_rod_query_error",
                    })
                    return
                _lightning_selection_echo = {
                    "mode": "render_search",
                    "query": lightning_query,
                    "query_mode": lightning_query_mode,
                    "match_scope": match_scope,
                }
            elif lightning_mode == "render_symbols":
                # DYNAMIC TAG-FREE BEACON SLICE in the docked modal. Resolves a
                # mixed UUID/symbol list to a resolved-id set via the SHARED
                # _project_render_symbols_from_cache (the SAME core the MCP-
                # return path uses -- resolution semantics cannot drift), then
                # injects a uuid-membership predicate at the ONE projection
                # point below. The projection root becomes the resolved LCA.
                _sym_list = [
                    str(s).strip()
                    for s in (lightning_req.get("symbols") or [])
                    if str(s).strip()
                ]
                if not _sym_list:
                    await _reply({
                        "success": False,
                        "error": (
                            "render_symbols requires a non-empty `symbols` list "
                            "(UUIDs and/or function/class/beacon names)."
                        ),
                    })
                    return
                _sym_roots_raw = lightning_req.get("root_uuids")
                if isinstance(_sym_roots_raw, str):
                    _sym_roots_raw = [_sym_roots_raw]
                _sym_roots = [
                    str(r).strip() for r in (_sym_roots_raw or []) if str(r).strip()
                ]
                if not _sym_roots:
                    await _reply({
                        "success": False,
                        "error": (
                            "render_symbols requires at least one root_uuid "
                            "(single or list) inside the selection to scope the "
                            "resolution. A vault-wide no-root mode is not "
                            "supported in v1."
                        ),
                    })
                    return
                _sym_favor = str(lightning_req.get("favor") or "uuid").strip().lower()
                if _sym_favor not in ("uuid", "symbol"):
                    await _reply({
                        "success": False,
                        "error": (
                            f"Unknown favor {_sym_favor!r}; use 'uuid' (default) "
                            "or 'symbol'."
                        ),
                    })
                    return
                # Resolve the passed root(s) against the cache via the narrow
                # UUID-OR-AP-ID resolver (UUID exact -> unique prefix -> AP-ID;
                # NO source-code symbol). These are SCOPE ROOTS, distinct from
                # the `symbols` list below, so a symbol resolver would be a
                # footgun here.
                from .client.api_client_nexus import resolve_uuid_or_anchor_point_handle
                _sym_resolved_roots: list[str] = []
                for _rr in _sym_roots:
                    _hh = resolve_uuid_or_anchor_point_handle(_rr, cache_by_id)
                    if _hh.get("resolved_uuid"):
                        _sym_resolved_roots.append(str(_hh["resolved_uuid"]))
                    else:
                        _err = _cache_root_resolution_error(_hh, display=_rr, label="root_uuid")
                        await _reply(_err or {
                            "success": False,
                            "error": f"root_uuid {_rr!r} could not be resolved.",
                        })
                        return
                _sym_resolved_roots = list(dict.fromkeys(_sym_resolved_roots))
                # NESTED suppress-config read (render_symbols is the ONE
                # Lightning Rod mode that needs it -- the absolute
                # global-suppression filter is part of RESOLUTION semantics, not
                # cosmetics). Mirrors the slice cell's nested Direction-A read;
                # fail loud on WS failure (a reachable tab with zero suppress
                # tags is NOT an error). Nested awaits are safe here because the
                # handler is dispatched as a task (see the DEADLOCK NOTE).
                ws_conn, ws_queue = get_ws_connection()
                if not (ws_conn and ws_queue):
                    await _reply({
                        "success": False,
                        "error": (
                            "No live Workflowy tab connected; cannot read the "
                            "global-suppression config required to resolve a "
                            "render_symbols slice."
                        ),
                    })
                    return
                _sym_cfg = await client._ws_request_response(
                    "get_slice_group_config",
                    ws_connection=ws_conn,
                    ws_queue=ws_queue,
                    target_tab=str(endpoint_id) if endpoint_id else None,
                    tab_optional=not bool(endpoint_id),
                    timeout_s=15.0,
                )
                _sym_suppress = _sym_cfg.get("f8_global_never_expand_tags")
                if not isinstance(_sym_suppress, list):
                    _sym_suppress = []
                # SHARED resolve -> scope -> suppress -> bucket -> LCA (the ONE
                # core; identical semantics to the MCP-return path).
                _proj = await _project_render_symbols_from_cache(
                    cache_by_id=cache_by_id,
                    symbols=_sym_list,
                    resolved_roots=_sym_resolved_roots,
                    suppress_tags=_sym_suppress,
                    favor=_sym_favor,
                )
                if not _proj.get("ok"):
                    await _reply({
                        "success": False,
                        "error": _proj.get("error") or "render_symbols projection failed.",
                    })
                    return
                _resolved_ids = _proj["resolved_ids"]
                _symbols_report_md = _proj["report_markdown"] or ""
                _symbols_resolution_report = _proj["resolution_report"]
                # The projection root is the resolved LCA; the membership is the
                # resolved-id predicate (the LCA only supplies the connective
                # spine). root_uuid is set here and used by the shared
                # projection block below exactly like the other lightning modes.
                root_uuid = str(_proj["lca_root"])
                member_predicate = (lambda node: str(node.get("id")) in _resolved_ids)
                _lightning_selection_echo = {
                    "mode": "render_symbols",
                    "symbols": _sym_list,
                    "root_uuids": _sym_resolved_roots,
                    "favor": _sym_favor,
                    "match_scope": match_scope,
                }

        # ROOT_UUID OVERRIDE / RAW-DUMP ROOT: resolve frame_root_uuid prefix-
        # tolerantly against the cache via the SAME shared Layer-1 primitive the
        # bare-root GLIMPSE + slice-override path use (so all root_uuid
        # resolution paths cannot drift). For the raw-dump cell this IS the
        # projection root; for the slice cell it OVERRIDES the group's default
        # root (NO containment check -- any cache-present node is a valid
        # scope). Fail loud on miss/ambiguity.
        if frame_root_uuid:
            # A root_uuid is a GENERIC Workflowy node, so accept a UUID
            # (exact/prefix) OR an [ap:CORE] anchor-point handle here too (never
            # a source-code symbol) -- the SAME shared UUID-OR-AP-ID resolver
            # the bare-root, slice-override, and push paths use. An agent push
            # already resolves the AP-ID upstream, so this is belt-and-
            # suspenders for that route AND the real resolver for any pasted /
            # client-originated frame that carries a raw AP-ID; all root_uuid
            # resolution paths thus cannot drift.
            from .client.api_client_nexus import resolve_uuid_or_anchor_point_handle
            _rh = resolve_uuid_or_anchor_point_handle(frame_root_uuid, cache_by_id)
            if _rh.get("resolved_uuid"):
                root_uuid = str(_rh["resolved_uuid"])
            elif _rh.get("candidates"):
                await _reply({
                    "success": False,
                    "error": (
                        f"root_uuid {frame_root_uuid!r} did not resolve exactly, but "
                        "its prefix matches multiple nodes -- retry with an exact UUID."
                    ),
                    "candidates": _rh["candidates"],
                })
                return
            else:
                await _reply({
                    "success": False,
                    "error": (
                        f"root_uuid {frame_root_uuid!r} is not present in the "
                        "/nodes-export cache; refresh the nodes cache and retry."
                    ),
                })
                return

        # -- DESCEND_POLICY boundary predicate -------------------------------
        if _descend_policy == "stop_at_child_anchors":
            if is_lightning and lightning_mode == "render_symbols":
                await _reply({"success": False, "error": "descend_policy='stop_at_child_anchors' is not meaningful for Lightning Rod render_symbols: symbols resolve to an explicit node set scoped by root_uuids, not a descendant walk."})
                return
            try:
                _anchor_tags, _gtags, _dparent, _settings_reply = (
                    await _resolve_note_session_config(str(endpoint_id) if endpoint_id else None)
                )
            except Exception as e:  # noqa: BLE001
                await _reply({"success": False, "error": ("descend_policy='stop_at_child_anchors' needs the live anchor-tag config, which could not be read (" + str(e) + "). Open Workflowy (with the GLIMPSE extension connected) and retry, or omit descend_policy.")})
                return
            boundary_predicate = build_anchor_boundary_predicate(
                _anchor_tags,
                local_postfixes=_local_anchor_postfixes_from_reply(_settings_reply),
            )

        # -- LIGHTNING ROD: gather short-circuit ------------------------------
        # A gather produces a TAG SET, not a node tree, so it does NOT flow
        # through the node-tree projection/sort/since machinery below. Its
        # serializer is the pure tag-domain render_tags_outline() -- the
        # documented INTENTIONAL SERIALIZATION SEAM (see _lightning_rod_from_
        # cache): the universal pipeline re-unifies at the FINAL-STRING
        # delivery boundary. The reply keeps the uniform shape: the outline
        # rides in the ONE rendered-string slot (`markdown` -- field name is
        # historical; render_scope.content_format='raw_text' tells the client
        # to paint it as plain text, never marked.parse), rows carry the single
        # synthetic scope-root row (tree_mode='root_only'), and the snapshot
        # pre-render makes the root row an instant lookup. sort/since are
        # meaningless for a tag set and are ignored (echoed back inert).
        if is_lightning and lightning_mode == "gather":
            gathered = gather_tags_in_subtree(cache_by_id, root_uuid, match_scope=match_scope, boundary_predicate=boundary_predicate)
            if gathered is None:
                await _reply({
                    "success": False,
                    "error": (
                        f"root_uuid {root_uuid!r} could not be walked from the "
                        "/nodes-export cache; refresh the cache and retry."
                    ),
                })
                return
            outline = render_tags_outline(gathered)
            _root_node = cache_by_id.get(root_uuid) or {}
            try:
                _root_name = client._strip_workflowy_dom_markup_for_preview(
                    str(_root_node.get("name") or "")
                )
            except Exception:
                _root_name = str(_root_node.get("name") or "")
            root_row = {
                "uuid": root_uuid,
                "depth": 0,
                "name": _root_name or root_uuid,
                "ancestor_path": [],
                "occurrence": 0,
            }
            # RESOLVED render_spec for the gather cell: the one incoming_spec
            # refined with the resolved root + the opaque gather selection
            # (kind flips to lightning_rod because lightning is now present).
            # since is threaded explicitly (the handler's stripped value) so
            # the echo is byte-identical to the prior scalar composition.
            gather_spec = incoming_spec.with_overrides(
                group_id=None,
                group_name=None,
                root_uuid=root_uuid,
                lightning={"mode": "gather", "match_scope": match_scope},
                since=since,
            )
            render_scope = _compose_render_scope_from_spec(gather_spec)
            if is_row_mode:
                # Only ONE legitimate row exists (the synthetic root row).
                # EXACT-OR-STALE, same contract as the node-tree row path.
                r_uuid = str((row_target or {}).get("uuid") or "")
                if r_uuid != root_uuid:
                    await _reply({
                        "success": True,
                        "slice_row_stale": True,
                        "markdown": "",
                        "cache_sourced": True,
                        "error": (
                            "This gather view has only its root row; re-apply "
                            "the Lightning Rod."
                        ),
                    })
                    return
                await _reply({
                    "success": True,
                    "markdown": outline,
                    "render_scope": render_scope,
                    "cache_sourced": True,
                    "truncated": False,
                })
                return
            await _reply({
                "success": True,
                "group_id": None,
                "group_name": None,
                "render_scope": render_scope,
                "markdown": outline,
                "rows": [root_row],
                "renders": {
                    _slice_row_key(root_row): {
                        "markdown": outline,
                        "truncated": False,
                    }
                },
                "render_mode": "snapshot",
                "sort_by": sort_by,
                "sort_direction": sort_direction,
                "cache_sourced": True,
                "pruned_collapsed_zombie_count": 0,
                "node_count": 1,
                "tags": gathered,
                "tag_count": len(gathered),
                "since_applied": None,
                "empty_window": False,
                "pending_expand_ids": [],
                "pending_collapse_ids": [],
                "pending_collapse_gated_by": {},
                "search_string_to_issue": "",
                "search_too_many_variants": False,
                "search_variant_term_count": 0,
                "warnings": [],
            })
            return

        # PROJECTION (the ONE divergence point of the whole feature).
        #   * RAW DUMP (is_raw_dump): build_slice_subtree_from_cache with
        #     member_all=True -- EVERY descendant, NO membership filter, and
        #     DELIBERATELY no Phase 2/3/4 (a raw dump has no slice-presentation
        #     policy). plan stays None so every slice-only output below emits
        #     empty (Tier-2 sync fields, search string, zombie count).
        #   * SLICE (else): the SHARED slice-projection funnel
        #     project_slice_final_subtree (Phase 1 membership -> Phase 2 plan ->
        #     Phase 3 collapse/expand apply -> Phase 4 render-only zombie prune)
        #     -- the SAME funnel _glimpse_slice_group_from_cache calls, so the
        #     Apply-slice modal and the slice-group GLIMPSE can never diverge on
        #     the projection. When a frame_root override was resolved above,
        #     root_uuid is that override (group tags/policy still drive it).
        plan: dict[str, Any] | None = None
        prune_meta: dict[str, Any] = {"pruned_zombie_count": 0}
        if is_lightning:
            # LIGHTNING cell (render_tags / render_search): Phase-1-only with
            # the validated member_predicate injected at the ONE generic
            # selection primitive -- structurally the raw-dump cell with a
            # predicate instead of member_all. plan stays None (no Phase 2/3/4,
            # no presentation policy), so every slice-only output below emits
            # empty and the client installs NO live-GUI-sync watcher.
            final_subtree = build_selected_subtree_from_cache(
                cache_by_id,
                root_uuid,
                member_predicate,
                exclude_completed=SERVER_SIDE_GLIMPSE_EXCLUDE_COMPLETED,
                boundary_predicate=boundary_predicate,
            )
            if final_subtree is None:
                await _reply({
                    "success": False,
                    "error": (
                        f"root_uuid {root_uuid!r} could not be projected from "
                        "the /nodes-export cache; refresh the cache and retry."
                    ),
                })
                return
        elif is_raw_dump:
            # exclude_completed: SERVER-SIDE GLIMPSE completed-node policy
            # (hardcoded). A push-to-modal IS a server-side (cache) GLIMPSE, so
            # the SAME Phase-1 admit-time prune applies to the raw-dump cell as
            # to the slice cell -- completed subtrees are dropped (root exempt).
            final_subtree = build_slice_subtree_from_cache(
                cache_by_id,
                root_uuid,
                [],
                member_all=True,
                exclude_completed=SERVER_SIDE_GLIMPSE_EXCLUDE_COMPLETED,
                boundary_predicate=boundary_predicate,
            )
            if final_subtree is None:
                await _reply({
                    "success": False,
                    "error": (
                        f"root_uuid {root_uuid!r} is not present in the "
                        "/nodes-export cache; refresh the nodes cache and retry."
                    ),
                })
                return
        else:
            try:
                final_subtree, plan, prune_meta = project_slice_final_subtree(
                    cache_by_id,
                    root_uuid,
                    active_prefixes,
                    auto_expand_postfix=auto_expand_postfix,
                    suppress_postfix=suppress_postfix,
                    deprecated_postfix=deprecated_postfix,
                    global_never_expand_tags=global_never_expand,
                    # SERVER-SIDE GLIMPSE completed-node policy (hardcoded);
                    # SAME Phase-1 admit-time prune as the GLIMPSE slice path,
                    # so the pushed modal and a returned slice-group GLIMPSE
                    # exclude completed subtrees identically (root exempt).
                    exclude_completed=SERVER_SIDE_GLIMPSE_EXCLUDE_COMPLETED,
                    # SELECTION scope: 'name' -> title-only slice membership;
                    # pure pass-through to Phase-1, orthogonal to the plan.
                    match_scope=match_scope,
                    boundary_predicate=boundary_predicate,
                )
            except SliceProjectionInvariantError as e:
                # Fail CLOSED + loud: a contraction node survived Phase 3 with
                # children (broken upstream invariant). Never render a corrupt slice.
                await _reply({
                    "success": False,
                    "error": f"Slice projection invariant violated: {e}",
                    "group_id": chosen.get("id"),
                    "group_name": chosen.get("name"),
                })
                return
            if final_subtree is None:
                await _reply({
                    "success": False,
                    "error": (
                        f"Slice group Root UUID {root_uuid!r} is not present in the "
                        "/nodes-export cache; refresh the nodes cache and retry "
                        "(or fix the group's Root UUID)."
                    ),
                    "group_id": chosen.get("id"),
                    "group_name": chosen.get("name"),
                })
                return
        plan_warnings = list((plan or {}).get("warnings") or [])
        _pruned_zombies = int((prune_meta or {}).get("pruned_zombie_count") or 0)
        # DEPRECATED-BODY SUPPRESSION (ap:DEPBOD): the Phase-2 surviving-
        # --deprecated header-only set for THIS projection. Only the SLICE cell
        # has a `plan` (raw-dump + Lightning Rod leave plan=None => empty set =>
        # no suppression, correct by construction). Derived ONCE here and
        # threaded into ALL THREE render call sites below (full-document,
        # single per-row, snapshot loop) so a row click never shows a body the
        # full-document render hid.
        _body_suppressed_ids = (plan or {}).get("body_suppressed_ids") or None

        # LIVE-GUI-SYNC SEARCH STRING (capped, middle-segment-aware). Compute it
        # HERE (not inline in the reply) so we can scan the cache for the actual
        # deprecated middle-segment variants under the root and enumerate them
        # as explicit negations -- Workflowy has no wildcard, so #P alone would
        # otherwise re-admit every P<middle>--deprecated. This is DISPLAY/
        # GUI-sync only: the render + membership were already computed by
        # project_slice_final_subtree over the cache and are NOT affected by
        # whether this string is renderable. When the enumerated negations blow
        # past the cap, compile_slice_search_expression returns
        # search_string=None + too_many_variants=True and we forward the refusal
        # (the one bundle keeps the tag set and the error welded together so the
        # filter and the search can never diverge).
        #
        # RAW-DUMP CELL: there are NO active prefixes (a raw dump has no slice
        # tags), so there is NO membership search to shape the live GUI with.
        # We emit an EMPTY search bundle -- the client's live-GUI-sync watcher
        # treats an empty search_string as its documented 'skip live-GUI sync'
        # path (there is likewise no expand/collapse plan for a raw dump). This
        # is exactly GPT-5.5's caution: never install a slice watcher with a
        # stale/absent group context on a bare root push.
        if is_raw_dump or is_lightning or _descend_policy != "all":
            _slice_search = {
                "search_string": "",
                "too_many_variants": False,
                "term_count": 0,
            }
        else:
            _dep_variants = collect_deprecated_variant_tags(
                cache_by_id,
                root_uuid,
                active_prefixes,
                deprecated_postfix=deprecated_postfix,
                auto_expand_postfix=auto_expand_postfix,
                suppress_postfix=suppress_postfix,
            )
            _slice_search = compile_slice_search_expression(
                active_prefixes,
                deprecated_postfix=deprecated_postfix,
                deprecated_variants_by_prefix=_dep_variants,
            )

        # Root regime seed (zoom-proof) -- identical to the GLIMPSE markdown
        # path; the root is the group's root_uuid, fully resolvable in cache.
        try:
            root_seed = client._root_in_non_md_file_from_cache(root_uuid, cache_by_id)
        except Exception:
            root_seed = False

        # PROJECTED RENDER TREE: apply the optional timestamp sort, then this
        # single tree is the source of truth for BOTH the full-document render
        # AND the navigable top-half tree-view rows (so they mirror each other
        # exactly -- incl. the trie-merge's re-emitted straddled ancestors when
        # sorted). preview_nodes[0] is the tree _build_modal_rows walks.
        preview_nodes: list[dict[str, Any]] = [final_subtree]
        if sort_by in ("created", "modified"):
            reordered = client._reorder_tree_by_timestamp(
                preview_nodes,
                sort_by=sort_by,
                direction=sort_direction,
                cache_by_id=cache_by_id,
            )
            if reordered:
                preview_nodes = reordered

        # `since` FILTER (run LAST -- after Phase 1/2/3 AND the timestamp sort
        # -- exactly like the GLIMPSE cache tail _render_cache_subtree_glimpse
        # and the DOM-modal path). DELEGATED WHOLLY to the ONE shared
        # orchestrator apply_since_to_forest (glimpse_since_policy), the SAME
        # entry point every other surface uses, so the slice modal, GLIMPSE
        # slice, and DOM modal can never drift on `since` semantics. All three
        # forms are valid on the SLICE source:
        #   * item-count ('last N') -> tail of the current order; NO sort.
        #   * time WINDOW -> data-leading-edge pivot; computed inside.
        #   * 'curated' -> the curation high-water mark over THIS group's
        #     active prefixes -- the ONE fact the pure module cannot know, so
        #     we compute it HERE (only when since_is_curated, to avoid the
        #     expensive scan otherwise) and INJECT it as curated_pivot_ts.
        # since-without-sort / malformed were already rejected by the fail-fast
        # guard above; we forward the raw token and take the pruned forest.
        since_applied = None
        empty_window = False
        if since:
            _curated_pivot_ts = None
            if since_is_curated:
                _curated_pivot_ts = _compute_curated_high_water_mark(
                    cache_by_id=cache_by_id,
                    root_uuid=root_uuid,
                    active_prefixes=active_prefixes,
                    sort_by=sort_by,
                    direction=sort_direction,
                )
            pruned, since_applied, _since_err = _apply_since_to_forest(
                preview_nodes,
                since_token=since,
                sort_by=sort_by,
                direction=sort_direction,
                cache_by_id=cache_by_id,
                curated_pivot_ts=_curated_pivot_ts,
            )
            if not _since_err:
                if not pruned and since_applied is not None:
                    # A valid empty answer (nothing in the window / count 0 /
                    # curation cursor caught up). Distinguish from the
                    # "nothing to anchor to" no-op: the orchestrator returns the
                    # input unchanged (identity) when there was no pivot, so an
                    # empty result here means the prune genuinely selected none.
                    empty_window = True
                    preview_nodes = []
                elif pruned is not None:
                    preview_nodes = pruned
        render_tree = preview_nodes[0] if preview_nodes else final_subtree

        # FULL-DOCUMENT render (the primary Apply-slice value: the whole slice
        # as one complete, scroll-free Markdown string). When `since` pruned
        # everything (empty_window), preview_nodes is [] -> render an empty
        # document (a valid answer, e.g. once the curation cursor caught up).
        # PHASE 1 MULTI-SELECT (ap:MULTISEL): when a mode='rows' focus is
        # present, the 'full document' becomes the MINIMAL COVERING SUBTREE
        # over the selected rows. We materialize it (exact-or-error, ALL-OR-
        # NOTHING via the pre-validation below) and render the materializer's
        # note-preserving render_forest + render-forest-keyed policy through
        # the FOCUS-AGNOSTIC composer -- exactly as the single-row cache-tail
        # path does, but with the rows focus. A FocusResolutionError (a stale
        # selected row) is translated to the same slice_row_stale reply the
        # per-row path emits. No rows focus => the plain full render, byte-for-
        # byte unchanged.
        if _multi_focus is not None and preview_nodes:
            from .cache_render_spec import FocusResolutionError as _FRE
            try:
                _mrd_multi = client.materialize_from_document_forest(
                    preview_nodes,
                    focus=_multi_focus,
                    deprecated_ids=(
                        set(_body_suppressed_ids) if _body_suppressed_ids else None
                    ),
                )
            except _FRE:
                # NB: _grp_id/_grp_name are computed further below (after this
                # render block), so derive the group fields inline from the
                # already-resolved `chosen` group for this early stale reply.
                await _reply({
                    "success": True,
                    "slice_row_stale": True,
                    "markdown": "",
                    "group_id": (chosen.get("id") if isinstance(chosen, dict) else None),
                    "group_name": (chosen.get("name") if isinstance(chosen, dict) else None),
                    "cache_sourced": True,
                    "error": (
                        "A selected row no longer matches the current "
                        "cache/config. Re-apply the view (and refresh the "
                        "nodes cache if you edited Workflowy)."
                    ),
                })
                return
            markdown = client._build_markdown_preview_from_tree(
                _mrd_multi.render_forest,
                suppress_metadata=True,
                root_in_non_md_file=root_seed,
                headings_only=headings_only,
                render_policy=_mrd_multi.policy_by_occurrence,
            )
        else:
            markdown = client._build_markdown_preview_from_tree(
                preview_nodes,
                suppress_metadata=True,
                root_in_non_md_file=root_seed,
                headings_only=headings_only,
                # DEPRECATED-BODY SUPPRESSION (ap:DEPBOD): full-document render.
                body_suppressed_ids=_body_suppressed_ids,
            )

        # RENDER_SYMBOLS REPORT PLACEMENT (row-0 / full-document ONLY): append
        # the in-band '## Unresolved / ambiguous symbols' section to the
        # FULL-DOCUMENT markdown only -- NOT to per-row views (which are
        # rendered below via _render_slice_row_view and would otherwise repeat
        # the report on every row, per the report-placement decision). The
        # structured resolution_report is surfaced as a reply field (see the
        # full-document reply). In SNAPSHOT mode the row-0 entry IS this
        # full-document markdown, so the appended report rides along naturally.
        if _symbols_report_md and isinstance(markdown, str):
            markdown = markdown.rstrip("\n") + "\n\n" + _symbols_report_md

        # NAVIGABLE TREE-VIEW ROWS: the ordered (uuid, depth, name,
        # ancestor_path, occurrence) rows for the top-half list, derived from
        # the SAME projected (and sorted) render tree the document renders, so
        # the list and the document agree by construction. Always emitted for a
        # slice (unlike the DOM modal, which omits rows unless a sort is active)
        # -- displaySliceInDock populates the top list from these instead of
        # blanking it.
        rows = client._build_modal_rows(render_tree)

        # Group id/name for reply payloads. None for a raw-dump push (no group);
        # the client already tolerates absent group fields (it keys the dock on
        # request_id + renders whatever markdown/rows come back, group-agnostic).
        _grp_id = chosen.get("id") if isinstance(chosen, dict) else None
        _grp_name = chosen.get("name") if isinstance(chosen, dict) else None

        # SERVER-AUTHORITATIVE render_scope echo (Option Y). Composed ONCE here,
        # BEFORE the per-row branch, so BOTH the full-document reply AND the
        # per-row reply echo the IDENTICAL scope object. The per-row path runs
        # the same scope resolution + projection as the full-document path
        # (same root_uuid / active_prefixes / sort / since) -- it differs ONLY
        # in rendering one row's option-Y view vs the whole document and in the
        # reply action name -- so the render_scope is the same by construction.
        # The client currently DISCARDS it on the per-row path (the scope was
        # already adopted on the full-document render that preceded the row
        # click), but echoing it keeps every render reply's shape uniform so any
        # consumer can treat them identically. Holds ONLY normalized structured
        # fields; the footer composes any human string from them.
        # RESOLVED render_spec: the ONE incoming_spec refined with the
        # RESOLVED scope -- canonical group id/name, the actually-resolved
        # projection root_uuid, and the opaque lightning selection echo -- so
        # render_scope is composed FROM the same spec the projection ran on
        # (invariants 3 + 4). The kind is set EXPLICITLY from the handler's
        # authoritative cell booleans rather than inherited from the incoming
        # frame, because the SLICE cell can fall back to the ACTIVE group when
        # the frame carried no group_id (frame kind 'raw_root' but a real slice
        # render): lightning > raw_root > slice_override > slice, matching the
        # scalar composer's precedence. `since` is threaded as the handler's
        # stripped value; search_too_many_variants is a POST-RENDER fact passed
        # to the bridge kwarg (never a spec input field).
        if is_lightning:
            _resolved_kind = "lightning_rod"
        elif is_raw_dump:
            _resolved_kind = "raw_root"
        elif bool(frame_root_uuid):
            _resolved_kind = "slice_override"
        else:
            _resolved_kind = "slice"
        render_spec = incoming_spec.with_overrides(
            kind=_resolved_kind,
            group_id=_grp_id,
            group_name=_grp_name,
            root_uuid=root_uuid,
            since=since,
            lightning=(_lightning_selection_echo if is_lightning else None),
            # FOCUS echo (row-as-render-primitive): a focused render's
            # render_scope honestly carries the focus it rendered (None for a
            # full-document render). This is what makes the RESOLVED spec a
            # faithful, reusable description of a focused render -- the
            # agent-facing 'GLIMPSE what the modal is showing right now'
            # capability round-trips the focus like every other scope field.
            # `focus` is already the canonical dict (from incoming_spec.focus /
            # the legacy-flat fallback above).
            focus=focus,
        )
        render_scope = _compose_render_scope_from_spec(
            render_spec,
            # UNMOORED SIGNAL: fold the too-many-variants refusal into the ONE
            # live_gui_sync_supported flag the composer emits (raw dump /
            # descend_policy / too-many-variants / lightning). A POST-RENDER
            # fact, so it rides the bridge kwarg, not the spec. _slice_search
            # was computed just above.
            search_too_many_variants=bool(_slice_search.get("too_many_variants")),
        )

        # PER-ROW MODE: render ONLY the requested row's option-Y view and reply
        # render_slice_row_result. EXACT-TRIPLE-OR-STALE drift policy (Dan,
        # Addendum 2 Decision 5): the requested (uuid, ancestor_path,
        # occurrence) must match a row in THIS re-projection exactly; if it does
        # not (the slice changed shape since the client built its row list, and
        # the nodes cache was not refreshed), return a clear stale response so
        # the client can re-apply -- never silently render a different node.
        if is_row_mode:
            r_uuid = str((row_target or {}).get("uuid") or "")
            r_path = [str(p) for p in ((row_target or {}).get("ancestor_path") or [])]
            try:
                r_occ = int((row_target or {}).get("occurrence") or 0)
            except (TypeError, ValueError):
                r_occ = 0
            want_key = _slice_row_key(
                {"uuid": r_uuid, "ancestor_path": r_path, "occurrence": r_occ}
            )
            matched = next(
                (rr for rr in rows if _slice_row_key(rr) == want_key), None
            )
            if matched is None:
                await _reply({
                    "success": True,
                    "slice_row_stale": True,
                    "markdown": "",
                    "group_id": _grp_id,
                    "group_name": _grp_name,
                    "cache_sourced": True,
                    "error": (
                        "This applied view no longer matches the current "
                        "cache/config (the clicked row is gone). Re-apply it "
                        "(and refresh the nodes cache if you edited "
                        "Workflowy)."
                    ),
                })
                return
            row_md = client._render_slice_row_view(
                render_tree, r_uuid, r_path,
                occurrence=r_occ,
                root_in_non_md_file=root_seed,
                headings_only=headings_only,
                # DEPRECATED-BODY SUPPRESSION (ap:DEPBOD): single on-demand
                # per-row render -- MUST match the full-document render.
                body_suppressed_ids=_body_suppressed_ids,
            )
            # LEAF COUNT (Feature 1): the number of LEAF nodes from THIS clicked
            # row DOWN to the end of the render order -- exactly the
            # since='last N' value to keep 'this row and everything below it'.
            # Computed over the SAME final render_tree, single-sourced on
            # collect_leaf_branches (the one leaf definition 'last N' counts).
            # None on an unresolvable focus -> the client simply omits the
            # ribbon label rather than showing a wrong number.
            _leaf_count = client._leaf_count_from_row(
                render_tree, r_uuid, r_path, occurrence=r_occ
            )
            await _reply({
                "success": True,
                "markdown": row_md if isinstance(row_md, str) else "",
                "group_id": _grp_id,
                "group_name": _grp_name,
                # Same server-authoritative render_scope the full-document reply
                # echoes (identical projection scope); the client discards it on
                # the per-row path but the reply shape stays uniform.
                "render_scope": render_scope,
                "cache_sourced": True,
                "truncated": False,
                # LEAF COUNT for the ribbon 'last N' label (None -> omit label).
                "leaf_count_from_row": _leaf_count,
            })
            return

        # SNAPSHOT vs SINGLE (mirror the DOM modal's threshold so a SMALL slice
        # does NOT pay a per-row re-projection on every tree-view click):
        #   * total rendered size <= threshold  -> SNAPSHOT: pre-render EVERY
        #     row's option-Y view ONCE, keyed by the row-identity triple, so
        #     row clicks are instant cache lookups (no round trip).
        #   * total > threshold                 -> SINGLE: omit the snapshot;
        #     the client requests one row's view on demand (render_slice_row),
        #     re-projecting + rendering just that occurrence.
        # We reuse the dock's configured prerender cap; fall back to a sane
        # default if the client did not forward one.
        try:
            threshold = int(data.get("max_prerender_chars") or 0)
        except (TypeError, ValueError):
            threshold = 0
        if threshold <= 0:
            threshold = 200000
        renders: dict[str, dict[str, Any]] | None = None
        total_chars = len(markdown) if isinstance(markdown, str) else 0
        if total_chars <= threshold and rows:
            renders = {}
            # The ROOT row's option-Y view (focus=None) IS the full document;
            # for render_symbols the full document carries the appended report,
            # so the root row's snapshot entry must ALSO carry it (row-0-only
            # report placement -- otherwise a snapshot row-0 click would show a
            # report-less document). Non-root rows never get the report.
            _root_row_uuid = str((rows[0].get("uuid") if rows else "") or "")
            for r in rows:
                rk = _slice_row_key(r)
                view = client._render_slice_row_view(
                    render_tree, r.get("uuid"), r.get("ancestor_path") or [],
                    occurrence=r.get("occurrence"),
                    root_in_non_md_file=root_seed,
                    headings_only=headings_only,
                    # DEPRECATED-BODY SUPPRESSION (ap:DEPBOD): snapshot per-row
                    # pre-render -- MUST match the full-document render.
                    body_suppressed_ids=_body_suppressed_ids,
                )
                if (
                    _symbols_report_md
                    and isinstance(view, str)
                    and str(r.get("uuid") or "") == _root_row_uuid
                    and int(r.get("occurrence") or 0) == 0
                    and not (r.get("ancestor_path") or [])
                ):
                    view = view.rstrip("\n") + "\n\n" + _symbols_report_md
                # LEAF COUNT (Feature 1) per snapshot row: leaves from THIS row
                # down to end-of-render (the since='last N' value). Pre-computed
                # here so a small-slice snapshot click (an instant cache lookup,
                # no round trip) paints the ribbon label without a server call,
                # identical to what the single-mode per-row reply returns.
                _row_leaf_count = client._leaf_count_from_row(
                    render_tree, r.get("uuid"), r.get("ancestor_path") or [],
                    occurrence=r.get("occurrence"),
                )
                renders[rk] = {
                    "markdown": view,
                    "truncated": False,
                    "leaf_count_from_row": _row_leaf_count,
                }

        def _node_count(node: dict[str, Any]) -> int:
            n = 1
            for ch in node.get("children") or []:
                if isinstance(ch, dict):
                    n += _node_count(ch)
            return n

        # (render_scope was composed ONCE above, before the per-row branch, so
        # both replies echo the identical object -- see that block.)
        await _reply({
            "success": True,
            "group_id": _grp_id,
            "group_name": _grp_name,
            # The server-authoritative render_scope (Option Y): every consumer
            # adopts THIS as the normalized ground truth of what was rendered,
            # regardless of which surface triggered the render.
            "render_scope": render_scope,
            "markdown": markdown if isinstance(markdown, str) else "",
            # ORDERED tree-view rows (uuid, depth, name, ancestor_path,
            # occurrence). The client renders the top-half list from these and
            # echoes a row's {uuid, ancestor_path, occurrence} triple back on a
            # click (render_slice_row) when not served from the snapshot.
            "rows": rows,
            # SNAPSHOT map (small slices only): row-key -> {markdown, truncated}.
            # Null for large slices (client falls back to on-demand per-row).
            "renders": renders,
            "render_mode": "snapshot" if renders is not None else "single",
            "sort_by": sort_by,
            "sort_direction": sort_direction,
            # cache_sourced=True tells the dock this render is COMPLETE BY
            # CONSTRUCTION (not a virtualized DOM walk), so it suppresses the
            # scroll-to-bottom warning -- the modal is trustworthy regardless
            # of where the live Workflowy view is scrolled. (The separate
            # GUI-sync countdown is Tier 2, not part of this reply.)
            "cache_sourced": True,
            # Phase-4 observability: how many collapsed-contraction zombie
            # leaves the shared funnel dropped from the render (the deliberate
            # cache-render-only divergence from the live Workflowy expansion
            # state). Lets the dock surface an info note that the slice actually
            # shrank; 0 when nothing was pruned.
            "pruned_collapsed_zombie_count": _pruned_zombies,
            # node_count reflects the FINAL rendered tree (post-`since`-prune):
            # render_tree is the pruned forest's root when `since` shrank it, or
            # final_subtree otherwise. Empty-window -> 0 (a valid answer).
            "node_count": 0 if empty_window else _node_count(render_tree),
            # `since` echo so the client footer can show the active window /
            # curation cursor + an empty-window notice.
            "since_applied": since_applied,
            "empty_window": empty_window,
            # --- Tier-2 deferred-on-scroll metadata (the live-GUI-sync watcher).
            #     Apply-slice renders the MODAL from cache (already correct); the
            #     live Workflowy GUI is NOT yet in the sliced shape. These let the
            #     client install an 'active slice watcher' that, as the user
            #     scrolls the GUI, fires each expand/collapse op by UUID -- a
            #     nested collapse gated until its enclosing expansion(s) (its
            #     gated_by list) have fired (asymmetric-merge requirement). The
            #     search string to (re)issue so the GUI shows the slice is
            #     search_string_to_issue. ---
            # RAW-DUMP CELL: plan is None -> these emit empty (via (plan or {})),
            # so the client installs NO live-GUI-sync watcher for a raw dump
            # (nothing to expand/collapse; the empty search_string below is its
            # documented 'skip sync' signal). (plan or {}) keeps the slice cell
            # byte-identical to before.
            # ⚙️ DISAMBIGUATION (this is the _handle_render_slice_modal reply): a
            #    BYTE-IDENTICAL-looking triple also lives in
            #    _handle_f8_expansion_plan above (search 'one-shot F8 executor').
            #    That copy uses bare plan.get (plan always set there); THIS copy
            #    uses (plan or {}).get because the raw-dump cell leaves plan None.
            #    Editing? Match on THIS comment / handler, not just the triple.
            "pending_expand_ids": (plan or {}).get("pending_expand_ids", []),
            "pending_collapse_ids": (plan or {}).get("pending_collapse_ids", []),
            "pending_collapse_gated_by": (plan or {}).get("pending_collapse_gated_by", {}),
            # LIVE-GUI-SYNC SEARCH STRING (capped). The membership FILTER is
            # already done (project_slice_final_subtree over the cache); this
            # string exists ONLY to shape the live Workflowy search box so the
            # main pane surfaces the slice. With the middle-segment wildcard,
            # every discovered `P<middle>--deprecated` variant must be negated
            # explicitly (Workflowy has no wildcard), which can EXPLODE the term
            # count -- so compile_slice_search_expression REFUSES over the cap
            # and returns search_string=None + too_many_variants=True. We pass
            # both through: the render is unaffected (it never needed the
            # string); the client just skips issuing the search and paints a
            # clear "too many tag variants to sync" message. search_string_to_
            # issue is '' (not None) when refused so the client's existing
            # empty-string "skip live-GUI sync" path fires cleanly.
            "search_string_to_issue": _slice_search["search_string"] or "",
            "search_too_many_variants": bool(_slice_search["too_many_variants"]),
            "search_variant_term_count": int(_slice_search.get("term_count") or 0),
            "warnings": plan_warnings,
            # RENDER_SYMBOLS: the structured resolution report (resolved/
            # ambiguous/unresolved/out_of_scope/all_suppressed buckets) so the
            # status bar can surface 'N symbols unresolved/ambiguous' without
            # the human having to scroll row 0. None for every non-symbols
            # render. Row-0 / full-document reply only (per the report-
            # placement decision); per-row replies omit it.
            "resolution_report": _symbols_resolution_report,
        })
    except Exception as e:  # noqa: BLE001
        # VISIBILITY HARDENING (Dan, July 2026): never fly blind on an empty
        # str(e). Some exceptions (bare raises, empty-key KeyError, assertions)
        # stringify to '', which previously produced a useless
        # 'handler error: ' log AND an empty error field on the reply -- exactly
        # the symptom seen when the push-to-modal path first exercised this
        # handler with a real timestamp sort. Log the exception TYPE + full
        # traceback (log_event/stderr is the only server log FastMCP surfaces),
        # and guarantee a NON-EMPTY error on the wire by falling back to the
        # exception's class name when its message is empty.
        import traceback as _tb
        _etype = type(e).__name__
        _emsg = str(e)
        log_event(
            f"render_slice_modal handler error [{_etype}]: {_emsg!r}\n"
            + _tb.format_exc(),
            "WS_HANDLER",
        )
        await _reply({
            "success": False,
            "error": _emsg or f"{_etype} (no message)",
            "error_type": _etype,
        })


# @beacon[
#   id=carto-rev-mat@_collect_bulk_materialize_leaves，
#   role=ƒ _collect_bulk_materialize_leaves(root, child_getter, note_getter, header_getter),
#   slice_labels=f9-f12-handlers,nexus-md-header-path,nexus-path-resolution-logic,carto-rev-markdown-materialize,core-v1-keep,
#   kind=ast,
#   comment=Bulk F12+4 qualification walk (source-agnostic). DFS over a tree (fed EITHER by the client visible-DOM payload OR the nodes-export cache subtree) applying the rules: recurse THROUGH folder/path nodes; into .md file nodes; SKIP+prune non-md file nodes; never qualify a node with children; qualify a childless non-path/non-file node iff its note (leading metadata block stripped) parses to >=1 markdown heading via _note_body_has_heading. Returns the ordered list of qualifying leaf descriptors.,
# ]
def _collect_bulk_materialize_leaves(
    *,
    root: dict[str, Any],
    child_getter,
    note_getter,
) -> list[dict[str, Any]]:
    """Walk a tree and return the ordered set of F12+4-qualifying leaves.

    Source-agnostic: ``root`` is a node dict, ``child_getter(node)`` returns a
    list of child node dicts (visible-DOM payload children, or cache children),
    and ``note_getter(node)`` returns the node's note text. This single walk
    therefore serves BOTH execution modes (visible-only payload, all-incl-hidden
    cache subtree).

    Per-node rules (the agreed decision tree):
      * Folder / path node (note is a Path: bare-segment or Root: header) ->
        recurse THROUGH it; never qualify it.
      * File node (note is a Path: <name>.<ext> header):
          - markdown (.md/.markdown) -> recurse INTO it.
          - any other extension      -> SKIP and DO NOT recurse (this is what
            structurally prevents exploding a .py).
      * Node WITH children (the child list is non-empty) -> never qualify;
        recurse into its children.
      * Childless, non-path, non-file node -> strip leading metadata block,
        run _note_body_has_heading; qualify iff >= 1 heading.

    Returns a list of ``{"id", "name", "note", "materialize_note"}`` dicts in
    document (pre-order) order. ``materialize_note`` is the metadata-stripped
    body that will be written to disk.
    """
    # markdown_roundtrip is a TOP-LEVEL module living at the project/install
    # root (NOT under workflowy_mcp). Mirror the import strategy used by
    # markdown_generate_pipeline.run_markdown_generate_pipeline: ensure the
    # project root is on sys.path, then importlib.import_module by name. A
    # naive `from .markdown_roundtrip import ...` would fail and silently
    # disable the heading detector (making the whole bulk walk find nothing).
    _note_body_has_heading = None  # type: ignore[assignment]
    try:
        import importlib as _importlib
        import sys as _sys
        from pathlib import Path as _Path
        _project_root = str(_Path(__file__).parent.parent.parent.resolve())
        if _project_root not in _sys.path:
            _sys.path.insert(0, _project_root)
        _mr = _importlib.import_module("markdown_roundtrip")
        _note_body_has_heading = getattr(_mr, "_note_body_has_heading", None)
    except Exception:  # noqa: BLE001
        _note_body_has_heading = None  # type: ignore[assignment]

    leaves: list[dict[str, Any]] = []
    seen: set[str] = set()

    def _visit(node: dict[str, Any]) -> None:
        if not isinstance(node, dict):
            return
        nid = node.get("id") or node.get("uuid")
        if nid is not None:
            nid = str(nid)
            if nid in seen:
                return
            seen.add(nid)
        note = str(note_getter(node) or "")
        children = child_getter(node) or []

        header = _node_is_path_or_file_header(note)
        if header is not None:
            kind, value = header
            if kind == "Path" and _path_value_looks_like_any_file(value):
                # FILE node.
                if _path_value_looks_like_markdown_file(value):
                    for ch in children:
                        _visit(ch)
                # else: non-markdown file -> skip + prune (do not recurse).
                return
            # Folder (Root: or bare Path:) -> recurse through, never qualify.
            for ch in children:
                _visit(ch)
            return

        # Plain (non-path, non-file) node.
        if children:
            # Has children -> never qualify; recurse.
            for ch in children:
                _visit(ch)
            return

        # Childless plain node -> candidate. Qualify iff markdown content.
        body = _strip_leading_cartographer_metadata_block(note)
        if not body or not body.strip():
            return
        is_md = False
        if _note_body_has_heading is not None:
            try:
                is_md = bool(_note_body_has_heading(body))
            except Exception:  # noqa: BLE001
                is_md = False
        if is_md and nid is not None:
            leaves.append({
                "id": nid,
                "name": str(node.get("name") or node.get("nm") or ""),
                "note": note,
            })

    # The root itself participates in the walk under the SAME rules: if the
    # root is a childless markdown-content leaf it qualifies; if it has
    # children we recurse; if it is a file/folder node we apply the file/folder
    # rule. This makes a single-node target behave identically to the existing
    # single-leaf F12+4 (a childless markdown root -> one leaf).
    _visit(root)
    return leaves


# @beacon[
#   id=carto-rev-mat@_build_cache_subtree_for_bulk_materialize，
#   role=⚡ _build_cache_subtree_for_bulk_materialize(root_uuid),
#   slice_labels=f9-f12-handlers,nexus-md-header-path,ra-workflowy-cache,nexus-path-resolution-logic,carto-rev-markdown-materialize,core-v1-keep,
#   kind=ast,
#   comment=Bulk F12+4 (mode B, recurse-all-incl-hidden) tree source: build a nested {id,name,note,children[]} subtree rooted at root_uuid directly from the /nodes-export cache, ignoring Workflowy expansion state entirely (like F12+3's synthetic-tree path). Returns the root node dict, or None if root not in cache.,
# ]
async def _build_cache_subtree_for_bulk_materialize(root_uuid: str) -> dict[str, Any] | None:
    """Build a nested subtree from the /nodes-export cache for the bulk walk.

    Used by the "recurse ALL incl. hidden" mode: the server walks the cache
    (authoritative, zoom/expansion-independent) rather than a client DOM
    payload. Returns ``{id, name, note, children: [...]}`` rooted at
    ``root_uuid`` (children nested recursively), or ``None`` when the root is
    not present in the cache.
    """
    client = get_client()
    all_nodes = client._get_nodes_export_cache_nodes()
    nodes_by_id: dict[str, dict[str, Any]] = {}
    children_by_parent: dict[str, list[dict[str, Any]]] = {}
    for n in all_nodes:
        nid = n.get("id")
        if not nid:
            continue
        nodes_by_id[str(nid)] = n
        pid = n.get("parent_id") or n.get("parentId")
        if pid:
            children_by_parent.setdefault(str(pid), []).append(n)

    root = nodes_by_id.get(str(root_uuid))
    if root is None:
        return None

    def _build(n: dict[str, Any], depth: int) -> dict[str, Any]:
        nid = str(n.get("id"))
        kids = children_by_parent.get(nid, []) if depth < 64 else []
        return {
            "id": nid,
            "name": str(n.get("name") or n.get("nm") or ""),
            "note": str(n.get("note") or n.get("no") or ""),
            "children": [_build(c, depth + 1) for c in kids],
        }

    return _build(root, 0)


# @beacon[
#   id=carto-rev-mat@_assign_collision_safe_md_filenames，
#   role=ƒ _assign_collision_safe_md_filenames(leaves, target_dir, nodes_by_id),
#   slice_labels=f9-f12-handlers,nexus-md-header-path,nexus-path-resolution-logic,carto-rev-markdown-materialize,core-v1-keep,
#   kind=ast,
#   comment=Bulk F12+4 filename assignment. ONE accumulating pass over the full qualifying-leaf set: derive each leaf's stem (FILEBASE-ancestor prefix + sanitized node name, same logic as single-node F12+4) and resolve collisions against BOTH on-disk files AND already-assigned in-set names (siblings can share identical markdown headings). The in-set reservation makes prior leaves act as though already on disk so the integer-suffix increment is race-free and deterministic.,
# ]
def _assign_collision_safe_md_filenames(
    *,
    leaves: list[dict[str, Any]],
    target_dir: str,
    nodes_by_id: dict[str, dict[str, Any]],
    default_folder: str | None,
) -> None:
    """Assign a collision-safe ``.md`` filename to every leaf, in place.

    Mutates each leaf dict, adding ``"filename"`` and ``"abs_path"`` keys.

    Collision domain (the key correctness property requested by Dan): the
    integer-suffix increment considers BOTH (a) files already on disk in
    ``target_dir`` AND (b) filenames already assigned to EARLIER leaves in this
    same batch. Two sibling markdown headings with identical text would
    otherwise both resolve to ``Same_Heading.md`` and the second would clobber
    the first (or race a mid-walk disk deletion). By reserving each assigned
    name in an in-memory set, prior leaves act as if already written to disk,
    so the second becomes ``Same_Heading_2.md`` deterministically -- with NO
    dependency on disk state changing during the walk.

    This mirrors the single-node F12+4 filename logic
    (``_sanitize_markdown_filename`` + nearest-ancestor ``FILEBASE:`` prefix
    via ``find_filebase_from_ancestors``), just applied as one accumulating
    batch pass.
    """
    import os as _os
    from .client.api_client_nexus import find_filebase_from_ancestors

    reserved: set[str] = set()  # lowercased filenames already taken (disk or in-set)

    def _disk_or_reserved(fn: str) -> bool:
        if fn.lower() in reserved:
            return True
        return _os.path.exists(_os.path.join(target_dir, fn))

    for leaf in leaves:
        node_stem = _os.path.splitext(_sanitize_markdown_filename(leaf.get("name")))[0]
        filebase = None
        try:
            filebase = find_filebase_from_ancestors(
                node_id=str(leaf["id"]),
                nodes_by_id=nodes_by_id,
            )
        except Exception:  # noqa: BLE001
            filebase = None
        if filebase:
            filebase_stem = _os.path.splitext(_sanitize_markdown_filename(filebase))[0]
            filename = _sanitize_markdown_filename(f"{filebase_stem} - {node_stem}")
        else:
            filename = f"{node_stem}.md"

        stem, ext = _os.path.splitext(filename)
        n = 2
        while _disk_or_reserved(filename):
            filename = f"{stem}_{n}{ext}"
            n += 1
        reserved.add(filename.lower())
        leaf["filename"] = filename
        leaf["abs_path"] = _os.path.join(target_dir, filename)


# @beacon[
#   id=carto-rev-mat@_handle_bulk_materialize_markdown，
#   role=⚡ _handle_bulk_materialize_markdown(data, websocket),
#   slice_labels=f9-f12-handlers,nexus-md-header-path,ra-websocket,nexus-path-resolution-logic,carto-rev-markdown-materialize,ra-carto-jobs,core-v1-keep,
#   kind=ast,
#   comment=Bulk F12+4 execution handler (action=bulk_materialize_markdown). Builds the tree (mode='visible' -> client visible_tree payload; mode='all' -> cache subtree), runs _collect_bulk_materialize_leaves, assigns collision-safe filenames across the whole in-memory set FIRST (single accumulating process, race-free), then for EACH qualifying leaf writes the metadata-stripped note to its .md, sets the node note (Path: header for persist, dummy MD_PATH: block for in-md-file persist, or clears for temp), patches the snapshot, and fires an INDEPENDENT detached F12+1 job per leaf (N status lines, no parent coordinator -- per Dan).,
# ]
async def _handle_bulk_materialize_markdown(data: dict[str, Any], websocket) -> None:
    """Handle bulk F12+4: explode every qualifying childless markdown leaf under a node.

    Payload keys:
      node_id:        the targeted root UUID.
      walk_mode:      'visible' (use the client-sent visible_tree payload) or
                      'all' (server walks the cache subtree, incl. hidden).
      visible_tree:   nested {root,children} payload (required for 'visible').
      persist_files:  bool -- KEEP each generated .md on disk (default False ->
                      throwaway temp regime, like single-node md-in-md delete).
      default_markdown_folder: extension default folder for temp/persistent .md.
      ancestors:      optional live DOM ancestor chain ([{id,note}, ...]) for the
                      ROOT, overlaid onto the cache for FILEBASE/dir resolution.
    """
    import os as _os

    node_id = data.get("node_id") or data.get("uuid") or data.get("target_uuid")
    walk_mode = str(data.get("walk_mode") or "all").strip().lower()
    persist_files = bool(data.get("persist_files"))
    default_folder = data.get("default_markdown_folder") or ""

    def _err(msg: str) -> None:
        log_event(f"_handle_bulk_materialize_markdown: {msg}", "WS_HANDLER")

    async def _fail(msg: str) -> None:
        await websocket.send(json.dumps({
            "action": "bulk_materialize_markdown_result",
            "success": False,
            "node_id": node_id,
            "error": msg,
        }))

    if not node_id:
        await _fail("No node_id provided in bulk_materialize_markdown payload")
        return

    client = get_client()

    # --- Build the tree to walk -------------------------------------------
    if walk_mode == "visible":
        vt = data.get("visible_tree")
        if not isinstance(vt, dict) or not vt.get("success", True):
            await _fail("walk_mode='visible' requires a successful visible_tree payload")
            return
        root_node = vt.get("root") if isinstance(vt.get("root"), dict) else None
        if root_node is None:
            await _fail("visible_tree payload missing root")
            return
        # Normalize: the payload's root carries top-level children separately.
        walk_root = {
            "id": root_node.get("id") or node_id,
            "name": root_node.get("name") or "",
            "note": root_node.get("note") or "",
            "children": vt.get("children") or [],
        }
    else:
        walk_root = await _build_cache_subtree_for_bulk_materialize(str(node_id))
        if walk_root is None:
            await _fail(f"node {node_id} not found in /nodes-export cache (cannot walk all-children)")
            return

    # --- Collect qualifying leaves ----------------------------------------
    leaves = _collect_bulk_materialize_leaves(
        root=walk_root,
        child_getter=lambda n: n.get("children") or [],
        note_getter=lambda n: n.get("note") or n.get("no") or "",
    )
    if not leaves:
        await websocket.send(json.dumps({
            "action": "bulk_materialize_markdown_result",
            "success": True,
            "node_id": node_id,
            "walk_mode": walk_mode,
            "leaf_count": 0,
            "launched": 0,
            "message": "No qualifying Markdown-content leaves found under this node.",
        }))
        return

    # --- Resolve target directory (single resolution for the whole batch) --
    # All leaves live under one root; per-leaf ancestor FILEBASE still differs,
    # but the DIRECTORY + temp-vs-persist regime is resolved from the ROOT's
    # ancestry (the leaves are descendants of the same enclosing file/folder).
    # We overlay any live DOM ancestor notes the client sent for the root.
    all_nodes = client._get_nodes_export_cache_nodes()
    nodes_by_id: dict[str, dict[str, Any]] = {
        str(n.get("id")): n for n in all_nodes if n.get("id")
    }
    # Also overlay the walked nodes themselves (visible payload may carry
    # fresher notes / nodes not yet in the cache) so FILEBASE/dir walks see them.
    def _overlay(node: dict[str, Any], parent_id: str | None) -> None:
        nid = node.get("id")
        if not nid:
            return
        nid = str(nid)
        existing = nodes_by_id.get(nid)
        merged = existing.copy() if existing else {"id": nid}
        if node.get("note") is not None:
            merged["note"] = node.get("note")
        if node.get("name") is not None and not merged.get("name"):
            merged["name"] = node.get("name")
        if parent_id and not (merged.get("parent_id") or merged.get("parentId")):
            merged["parent_id"] = parent_id
        nodes_by_id[nid] = merged
        for ch in (node.get("children") or []):
            _overlay(ch, nid)
    _overlay(walk_root, walk_root.get("parent_id") if isinstance(walk_root, dict) else None)

    payload_ancestors = data.get("ancestors")
    if isinstance(payload_ancestors, list):
        prev_id: str | None = str(node_id)
        for entry in payload_ancestors:
            if not isinstance(entry, dict):
                continue
            aid = entry.get("id")
            if not aid:
                continue
            aid = str(aid)
            anote = str(entry.get("note") or "")
            existing = nodes_by_id.get(aid)
            if existing is not None:
                existing["note"] = anote
            else:
                nodes_by_id[aid] = {"id": aid, "note": anote}
            # Stitch parent chain (leaf-first order).
            prev = nodes_by_id.get(prev_id) if prev_id else None
            if prev is not None and not (prev.get("parent_id") or prev.get("parentId")):
                prev["parent_id"] = aid
            prev_id = aid

    from .client.api_client_nexus import resolve_new_markdown_dir_from_ancestors
    # Resolve the directory/regime using the FIRST leaf as the probe (all
    # leaves share the same enclosing-file/folder ancestry for dir purposes;
    # the FILEBASE prefix is still resolved per-leaf in the filename pass).
    probe_id = str(leaves[0]["id"])
    try:
        target = resolve_new_markdown_dir_from_ancestors(
            node_id=probe_id,
            nodes_by_id=nodes_by_id,
            default_folder=default_folder or None,
        )
    except Exception as e:  # noqa: BLE001
        await _fail(f"Could not resolve target directory for bulk materialize: {e}")
        return

    target_dir = target.get("target_dir")
    path_value_is_relative = bool(target.get("path_value_is_relative"))
    is_temporary = bool(target.get("is_temporary"))
    if not target_dir or not _os.path.isdir(target_dir):
        await _fail(
            f"Resolved target directory does not exist on disk: {target_dir!r}. "
            "Create it, fix the ancestor Root:/Path:, or set a valid "
            "default_markdown_folder in the extension options."
        )
        return

    # --- Assign collision-safe filenames across the WHOLE set (one pass) ----
    _assign_collision_safe_md_filenames(
        leaves=leaves,
        target_dir=target_dir,
        nodes_by_id=nodes_by_id,
        default_folder=default_folder or None,
    )

    # In the temporary (md-inside-md) regime, the persist checkbox decides
    # whether each generated .md is kept (dummy MD_PATH: pointer) or thrown
    # away (delete after reconcile). Outside the temp regime, persist is the
    # natural state (the node becomes a real mapped FILE node) and the flag is
    # moot. We compute a single effective "keep" semantics per leaf below.
    from .client.api_client_nexus import _F12P4_DUMMY_BLOCK_COMMENT

    launched = 0
    results: list[dict[str, Any]] = []
    errors: list[dict[str, Any]] = []

    for leaf in leaves:
        lid = str(leaf["id"])
        abs_path = leaf["abs_path"]
        filename = leaf["filename"]
        raw_note = str(leaf.get("note") or "")
        body = _strip_leading_cartographer_metadata_block(raw_note)
        note_to_write = _inject_leading_text_heading_if_needed(body)
        if not note_to_write.strip():
            errors.append({"id": lid, "error": "empty body after metadata strip"})
            continue

        # 1) Write the .md.
        try:
            with open(abs_path, "w", encoding="utf-8") as f:
                f.write(note_to_write)
                if not note_to_write.endswith("\n"):
                    f.write("\n")
        except Exception as e:  # noqa: BLE001
            errors.append({"id": lid, "error": f"write failed: {e}"})
            continue

        # 2) Set the node note + decide temp-delete semantics.
        extra_job_fields: dict[str, Any] = {}
        new_note: str | None = None
        if is_temporary and not persist_files:
            # Throwaway split vehicle: clear the note, delete temp after reconcile.
            new_note = ""
            extra_job_fields = {
                "source_path_override": abs_path,
                "delete_temp_file_after": True,
            }
        elif is_temporary and persist_files:
            # Keep as a subset backing file: dummy MD_PATH: pointer, retain file.
            new_note = (
                "MD_PATH:\n"
                f"Path: {abs_path}\n"
                f"{_F12P4_DUMMY_BLOCK_COMMENT}\n"
                "---"
            )
            extra_job_fields = {
                "source_path_override": abs_path,
                "delete_temp_file_after": False,
            }
        else:
            # Persistent new-file regime (folder/plain context): the node
            # becomes a real mapped FILE node with a Path: header.
            path_value = filename if path_value_is_relative else abs_path
            new_note = f"Path: {path_value}"

        try:
            await client.update_node(
                node_id=lid,
                request=NodeUpdateRequest(note=new_note or ""),
            )
        except Exception as e:  # noqa: BLE001
            _err(f"failed to set note on leaf {lid}: {e} (split will still proceed)")

        # 3) Patch the on-disk snapshot so the detached worker sees the new note.
        if new_note:
            try:
                await client.patch_nodes_export_snapshot_on_disk(
                    [{"id": lid, "note": new_note}]
                )
            except Exception as e:  # noqa: BLE001
                _err(f"snapshot patch failed for leaf {lid}: {e}")
        try:
            client._mark_nodes_export_dirty([lid])
        except Exception:  # noqa: BLE001
            pass

        # 4) Fire an INDEPENDENT detached F12+1 job for this leaf (no parent
        # coordinator -- each gets its own widget status line, per Dan).
        async_result = await _start_carto_refresh_job(
            root_uuid=lid,
            mode="file",
            extra_job_fields=extra_job_fields or None,
        )
        entry = {"id": lid, "file_path": abs_path, "filename": filename}
        if isinstance(async_result, dict):
            for k in ("job_id", "pid", "detached", "mode", "log_file", "job_file"):
                if k in async_result:
                    entry[k] = async_result[k]
            if async_result.get("success", True):
                launched += 1
            else:
                entry["launch_error"] = async_result.get("error")
                errors.append({"id": lid, "error": async_result.get("error")})
        results.append(entry)

    log_event(
        f"Bulk F12+4 on {node_id} (mode={walk_mode}, persist={persist_files}, "
        f"is_temporary={is_temporary}): {len(leaves)} leaves, {launched} F12+1 jobs launched, "
        f"{len(errors)} errors",
        "WS_HANDLER",
    )
    await websocket.send(json.dumps({
        "action": "bulk_materialize_markdown_result",
        "success": True,
        "node_id": node_id,
        "walk_mode": walk_mode,
        "persist_files": persist_files,
        "is_temporary": is_temporary,
        "leaf_count": len(leaves),
        "launched": launched,
        "results": results,
        "errors": errors,
    }))


# @beacon[
#   id=auto-beacon@websocket_handler-kgmz,
#   role=websocket_handler,
#   slice_labels=f9-f12-handlers,ra-carto-jobs,ra-websocket,nexus--glimpse-extension,
#   kind=ast,
# ]
async def websocket_handler(websocket):
    """Handle WebSocket connections from Chrome extension.
    
    Uses message queue pattern to avoid recv() conflicts.
    
    Extension sends requests:
    {"action": "extract_dom", "node_id": "uuid"}
    
    Extension receives responses with DOM tree data.
    """
    global _ws_connection, _ws_message_queue
    
    log_event(f"WebSocket client connected from {websocket.remote_address}", "WS_HANDLER")
    _ws_connection = websocket
    _ws_message_queue = _WsRequestIdDemux()  # Fresh request-id demux for this connection
    
    try:
        # Keep connection alive - wait for messages indefinitely
        async for message in websocket:
            try:
                data = json.loads(message)
                action = data.get('action')
                if action is not None and action != 'carto_list_jobs':
                    log_event(f"WebSocket message received: {action}", "WS_HANDLER")
                
                # Broker handshake frames: never treat as a GLIMPSE response.
                # When this handler runs over a broker CLIENT connection, the
                # first inbound frame is the broker's hello_ack. Consume and
                # ignore handshake frames explicitly so they are never queued
                # into _ws_message_queue (where the GLIMPSE match-loop, seeing
                # no request_id, would otherwise accept one as a legacy frame).
                if action == 'hello' or data.get('type') in ('hello', 'hello_ack'):
                    continue

                # Handle ping to keep connection alive
                if action == 'ping':
                    await websocket.send(json.dumps({"action": "pong"}))
                    log_event("Sent pong response", "WS_HANDLER")
                    continue

                # Handle UUID path resolution requests (UUID Navigator)
                if action == 'resolve_uuid_path':
                    target_uuid = data.get('target_uuid') or data.get('uuid')
                    format_mode = data.get('format', 'f3')  # Default to compact f3 mode
                    await _resolve_uuid_path_and_respond(target_uuid, websocket, format_mode)
                    continue

                # Explicit cache refresh request from GLIMPSE client.
                if action == 'refresh_nodes_export_cache':
                    try:
                        await _request_nodes_export_cache_refresh_async(
                            reason="manual websocket cache refresh",
                            source="websocket:refresh_button",
                        )
                    except Exception as e:
                        log_event(
                            f"Failed to schedule /nodes-export cache refresh from WebSocket request: {e}",
                            "WS_HANDLER",
                        )
                        try:
                            await websocket.send(
                                json.dumps(
                                    {
                                        "action": "refresh_nodes_export_cache_result",
                                        "success": False,
                                        "error": str(e),
                                        "async_triggered": True,
                                    }
                                )
                            )
                        except Exception:
                            # Best-effort only; don't crash handler
                            pass
                    continue

                # Cache-refresh skip toggle: enable/disable bypass of pre+post
                # cache refreshes for a bounded window (default 60s). Used to
                # avoid serializing parallel F12+1 ops on non-overlapping files.
                # State is persisted to a SHARED on-disk file (see
                # _CACHE_REFRESH_SKIP_FILENAME / _set_cache_refresh_skip) so it
                # is global across all MCP servers under broker routing.
                if action == 'set_cache_refresh_skip':
                    try:
                        enabled = bool(data.get('enabled'))
                        duration_seconds = float(data.get('duration_seconds') or 60.0)
                        # Clamp duration to a sane range (1s to 1h).
                        if duration_seconds < 1.0:
                            duration_seconds = 1.0
                        if duration_seconds > 3600.0:
                            duration_seconds = 3600.0

                        # Persist to the SHARED on-disk deadline file so the
                        # toggle is global across all MCP servers (the broker
                        # may route this set on one server while the F12 work
                        # later runs on the primary). See module note on
                        # _CACHE_REFRESH_SKIP_FILENAME (Glitch 1 fix).
                        _set_cache_refresh_skip(enabled, duration_seconds)
                        if enabled:
                            log_event(
                                f"\U0001F6AB Cache-refresh skip toggle ENABLED for {duration_seconds:.0f}s (shared on-disk)",
                                "CACHE_SYNC",
                            )
                        else:
                            log_event(
                                "\u2705 Cache-refresh skip toggle DISABLED (shared on-disk)",
                                "CACHE_SYNC",
                            )

                        await websocket.send(json.dumps({
                            "action": "set_cache_refresh_skip_result",
                            "success": True,
                            "enabled": enabled,
                            "duration_seconds": duration_seconds if enabled else 0.0,
                            "remaining_seconds": _cache_refresh_remaining_seconds(),
                        }))
                    except Exception as e:
                        log_event(
                            f"set_cache_refresh_skip handler error: {e}",
                            "WS_HANDLER",
                        )
                        try:
                            await websocket.send(json.dumps({
                                "action": "set_cache_refresh_skip_result",
                                "success": False,
                                "error": str(e),
                            }))
                        except Exception:
                            pass
                    continue

                # Explicit cache snapshot save request from GLIMPSE client (no API calls).
                if action == 'save_nodes_export_cache':
                    try:
                        client = get_client()
                        result = await client.save_nodes_export_cache()
                        await websocket.send(
                            json.dumps(
                                {
                                    "action": "save_nodes_export_cache_result",
                                    **result,
                                }
                            )
                        )
                        if result.get("success"):
                            log_event(
                                f"Saved /nodes-export cache snapshot via WebSocket request: {result.get('snapshot_path')}",
                                "WS_HANDLER",
                            )
                        else:
                            log_event(
                                f"save_nodes_export_cache reported failure: {result.get('error')}",
                                "WS_HANDLER",
                            )
                    except Exception as e:
                        log_event(
                            f"Failed to save /nodes-export cache snapshot from WebSocket request: {e}",
                            "WS_HANDLER",
                        )
                        try:
                            await websocket.send(
                                json.dumps(
                                    {
                                        "action": "save_nodes_export_cache_result",
                                        "success": False,
                                        "error": str(e),
                                    }
                                )
                            )
                        except Exception:
                            # Best-effort only; don't crash handler
                            pass
                    continue

                # Optional: mutation notifications from Workflowy desktop
                # (e.g., extension sends notify_node_mutated when a node changes).
                if action == 'notify_node_mutated':
                    # Preferred payload (v3.9.2+): "nodes" = [{"id": "...", "name": "..."}, ...]
                    # Legacy payloads: "node_ids" (list[str]) or "node_id" (str).
                    nodes_payload = data.get('nodes') or []
                    node_ids = data.get('node_ids') or data.get('node_id') or []
                    if isinstance(node_ids, str):
                        node_ids = [node_ids]

                    named_entries: list[str] = []

                    # If structured nodes are present, trust them and derive both
                    # IDs and names from that payload for better logging.
                    if isinstance(nodes_payload, list) and nodes_payload:
                        node_ids = []
                        for entry in nodes_payload:
                            if not isinstance(entry, dict):
                                continue
                            nid = entry.get('id') or entry.get('uuid')
                            name = entry.get('name')
                            if not nid:
                                continue
                            node_ids.append(nid)
                            if name is not None:
                                named_entries.append(f"{nid} ({name!r})")
                            else:
                                named_entries.append(str(nid))
                    else:
                        # Fallback: no structured nodes payload; log bare IDs only.
                        named_entries = [str(nid) for nid in node_ids]

                    try:
                        client = get_client()
                        client._mark_nodes_export_dirty(node_ids)
                        log_event(
                            "Marked mutated nodes as dirty in /nodes-export cache: "
                            + ", ".join(named_entries),
                            "WS_HANDLER",
                        )
                        # NOTE: Cache refresh is LAZY - only triggered when UUID path is
                        # requested AND the path intersects a dirty ID. This prevents rate
                        # limiting from eager refreshes.
                    except Exception as e:
                        log_event(
                            f"Failed to mark /nodes-export cache dirty from WebSocket notification: {e}",
                            "WS_HANDLER",
                        )
                    continue

                # F10-driven: open associated code file in WindSurf from the hovered node
                if action == 'open_node_in_windsurf':
                    try:
                        await _handle_open_node_in_windsurf(data, websocket)
                    except Exception as e:
                        log_event(
                            f"open_node_in_windsurf handler error: {e}",
                            "WS_HANDLER",
                        )
                        try:
                            await websocket.send(
                                json.dumps(
                                    {
                                        "action": "open_node_in_windsurf_result",
                                        "success": False,
                                        "node_id": data.get('node_id'),
                                        "error": str(e),
                                    }
                                )
                            )
                        except Exception:
                            # Best-effort only; do not crash the handler on error reporting
                            pass
                    continue

                # F12-driven: refresh Cartographer FILE node in Workflowy from source
                if action == 'refresh_file_node':
                    try:
                        await _handle_refresh_file_node(data, websocket)
                    except Exception as e:
                        log_event(
                            f"refresh_file_node handler error: {e}",
                            "WS_HANDLER",
                        )
                        try:
                            await websocket.send(
                                json.dumps(
                                    {
                                        "action": "refresh_file_node_result",
                                        "success": False,
                                        "node_id": data.get('node_id'),
                                        "error": str(e),
                                    }
                                )
                            )
                        except Exception:
                            # Best-effort only; do not crash the handler on error reporting
                            pass
                    continue

                # F12-driven: refresh Cartographer FOLDER subtree (multi-file sync)
                if action == 'refresh_folder_node':
                    try:
                        await _handle_refresh_folder_node(data, websocket)
                    except Exception as e:
                        log_event(
                            f"refresh_folder_node handler error: {e}",
                            "WS_HANDLER",
                        )
                        try:
                            await websocket.send(
                                json.dumps(
                                    {
                                        "action": "refresh_folder_node_result",
                                        "success": False,
                                        "node_id": data.get('node_id'),
                                        "error": str(e),
                                    }
                                )
                            )
                        except Exception:
                            # Best-effort only; do not crash the handler on error reporting
                            pass
                    continue

                # F12 popup: batch-apply Workflowy metadata (tags/comment/role)
                # to eligible AST / beacon nodes under a FILE or FOLDER root, then
                # refresh each touched file once.
                #
                # Cache-first source-of-truth (Dan, 2026-04-30):
                # We deliberately IGNORE any visible_tree payload sent by the
                # Chrome extension and instead force a cache refresh and
                # synthesize the tree from /nodes-export. This eliminates the
                # scroll/expansion-state confounding variable: the bulk apply
                # operates on the entire FILE/FOLDER subtree as it exists in
                # Workflowy, regardless of what the user has expanded in the
                # GUI. The Chrome extension may continue to send a payload for
                # backwards compatibility but it is no longer used.
                if action == 'bulk_apply_visible_nodes':
                    try:
                        root_uuid = str(data.get('root_uuid') or data.get('node_id') or '').strip()
                        root_mode = str(data.get('root_mode') or '').strip().lower()
                        if not root_uuid:
                            raise ValueError('Missing root_uuid in bulk_apply_visible_nodes payload.')
                        if root_mode not in {'file', 'folder'}:
                            raise ValueError(f'Unsupported root_mode for bulk apply: {root_mode!r}')

                        # Mandatory pre-flight: see _handler_preflight_cache_quiescence
                        # docstring for rationale (carto-jobs quiescent + cache refresh).
                        await _handler_preflight_cache_quiescence(
                            reason=f"bulk_apply_visible_nodes preflight for {root_uuid}",
                            source="bulk_apply_visible_nodes",
                        )

                        synthetic_visible_tree = await _build_synthetic_visible_tree_from_cache(
                            root_uuid,
                            reason=f"bulk_apply_visible_nodes for {root_uuid}",
                        )

                        result = await _start_carto_bulk_visible_apply_job(
                            root_uuid=root_uuid,
                            mode=root_mode,
                            visible_tree_payload=synthetic_visible_tree,
                        )
                        await websocket.send(
                            json.dumps(
                                {
                                    'action': 'bulk_apply_visible_nodes_result',
                                    **result,
                                }
                            )
                        )
                    except Exception as e:
                        log_event(
                            f"bulk_apply_visible_nodes handler error: {e}",
                            "WS_HANDLER",
                        )
                        try:
                            await websocket.send(
                                json.dumps(
                                    {
                                        'action': 'bulk_apply_visible_nodes_result',
                                        'success': False,
                                        'error': str(e),
                                    }
                                )
                            )
                        except Exception:
                            pass
                    continue

                if action == 'generate_markdown_file':
                    try:
                        await _handle_generate_markdown_file(data, websocket)
                    except Exception as e:
                        log_event(f"generate_markdown_file handler error: {e}", "WS_HANDLER")
                    continue

                # F12+4: materialize a node's NOTE (raw Markdown blob) into a NEW
                # on-disk Markdown FILE node, then auto-run F12+1 to map it.
                if action == 'materialize_markdown_file':
                    try:
                        await _handle_materialize_markdown_file(data, websocket)
                    except Exception as e:
                        log_event(f"materialize_markdown_file handler error: {e}", "WS_HANDLER")
                        try:
                            await websocket.send(json.dumps({
                                "action": "materialize_markdown_file_result",
                                "success": False,
                                "node_id": data.get('node_id'),
                                "error": str(e),
                            }))
                        except Exception:
                            pass
                    continue

                # F12+4 BULK eligibility query: the FIRST server-queried F12
                # menu-visibility check. The client asks (on popup-open) whether
                # the F12+4 entry should appear for the hovered node and which
                # bulk sub-options enable. The server walks the cache ancestor
                # chain (zoom-proof) + the client's visible/hidden child booleans.
                if action == 'classify_bulk_materialize':
                    try:
                        await _handle_classify_bulk_materialize(data, websocket)
                    except Exception as e:
                        log_event(f"classify_bulk_materialize handler error: {e}", "WS_HANDLER")
                        try:
                            await websocket.send(json.dumps({
                                "action": "classify_bulk_materialize_result",
                                "success": False,
                                "node_id": data.get('node_id'),
                                "error": str(e),
                            }))
                        except Exception:
                            pass
                    continue

                # F12+4 BULK execution: explode every qualifying childless
                # markdown-content leaf under the targeted node. walk_mode
                # 'visible' uses the client visible_tree payload; 'all' walks
                # the cache subtree incl. hidden children. Fires N independent
                # detached F12+1 jobs (one widget status line each).
                if action == 'bulk_materialize_markdown':
                    try:
                        await _handle_bulk_materialize_markdown(data, websocket)
                    except Exception as e:
                        log_event(f"bulk_materialize_markdown handler error: {e}", "WS_HANDLER")
                        try:
                            await websocket.send(json.dumps({
                                "action": "bulk_materialize_markdown_result",
                                "success": False,
                                "node_id": data.get('node_id'),
                                "error": str(e),
                            }))
                        except Exception:
                            pass
                    continue

                # F12+3 BULK eligibility query: like the F12+4 bulk verdict but
                # for F12+3 (Markdown regenerate). Decides whether the BULK
                # F12+3 entry appears for the hovered node. The server walks
                # the cache ancestor chain (zoom-proof); no child-visibility
                # input is needed (F12+3 bulk has no availability submenu).
                if action == 'classify_bulk_f12p3':
                    try:
                        await _handle_classify_bulk_f12p3(data, websocket)
                    except Exception as e:
                        log_event(f"classify_bulk_f12p3 handler error: {e}", "WS_HANDLER")
                        try:
                            await websocket.send(json.dumps({
                                "action": "classify_bulk_f12p3_result",
                                "success": False,
                                "node_id": data.get('node_id'),
                                "error": str(e),
                            }))
                        except Exception:
                            pass
                    continue

                # F12+3 BULK execution: regenerate every Markdown FILE node
                # under the targeted node. walk_mode 'visible' uses the client
                # visible_tree payload; 'all' walks the cache subtree incl.
                # hidden children. Fires N independent detached F12+3 jobs
                # (one widget status line each).
                if action == 'bulk_generate_markdown':
                    try:
                        await _handle_bulk_generate_markdown(data, websocket)
                    except Exception as e:
                        log_event(f"bulk_generate_markdown handler error: {e}", "WS_HANDLER")
                        try:
                            await websocket.send(json.dumps({
                                "action": "bulk_generate_markdown_result",
                                "success": False,
                                "node_id": data.get('node_id'),
                                "error": str(e),
                            }))
                        except Exception:
                            pass
                    continue

                # Docked Markdown modal SERVER render: the browser sends its
                # visible tree and the server composes the per-row Markdown
                # STRING(s). mode 'snapshot' pre-renders all rows; 'single'
                # renders one focus_leaf row's option-Y view. Rides the
                # request_id correlation rail (client-minted) so the reply
                # returns to the originating tab. See _handle_render_markdown_modal.
                if action == 'render_markdown_modal':
                    try:
                        await _handle_render_markdown_modal(data, websocket)
                    except Exception as e:
                        log_event(f"render_markdown_modal handler error: {e}", "WS_HANDLER")
                        try:
                            await websocket.send(json.dumps({
                                "action": "render_markdown_modal_result",
                                "success": False,
                                "request_id": data.get('request_id'),
                                "error": str(e),
                            }))
                        except Exception:
                            pass
                    continue

                # Slice-group copy button: compile the Workflowy membership
                # search string for a slice group, server-side (single
                # compiler). This handler does a NESTED Direction-A
                # get_slice_group_config round-trip back to the originating
                # tab to read live settings, so it MUST run as a TASK — NOT
                # inline await — or it would deadlock the websocket_handler
                # pump (the nested reply can only be enqueued by THIS loop).
                # This is the first member of the "browser-initiated handler
                # that calls back to the browser" category (Option A); the
                # future F8 expansion-plan handler will join it. The handler
                # owns its own correlated reply (request_id), so fire-and-
                # forget the task here.
                if action == 'compile_slice_search':
                    asyncio.create_task(_handle_compile_slice_search(data, websocket))
                    continue

                # F8-keypress expansion-plan handler. TASK-DISPATCHED (NOT
                # awaited inline) for the SAME reason as compile_slice_search:
                # it does a nested Direction-A get_slice_group_config read back
                # to the originating tab, which awaits a frame the
                # websocket_handler pump must read+enqueue -- awaiting it inline
                # would deadlock the single pump. See _handle_f8_expansion_plan.
                if action == 'f8_expansion_plan':
                    asyncio.create_task(_handle_f8_expansion_plan(data, websocket))
                    continue

                # Apply-slice (Tier 1): render a slice group's docked-modal view
                # from the CACHE-projected slice (complete by construction, no
                # virtualized DOM / scroll dependency). TASK-DISPATCHED (NOT
                # awaited inline) for the SAME reason as compile_slice_search /
                # f8_expansion_plan: it does a nested Direction-A
                # get_slice_group_config read back to the originating tab, which
                # awaits a frame the websocket_handler pump must read+enqueue --
                # awaiting it inline would deadlock the single pump. See
                # _handle_render_slice_modal. The handler owns its own correlated
                # reply (request_id), so fire-and-forget the task here.
                if action == 'render_slice_modal':
                    asyncio.create_task(_handle_render_slice_modal(data, websocket))
                    continue

                # Apply-slice PER-ROW on-demand render (the SINGLE / above-
                # threshold path: a tree-view row click when the full snapshot
                # was not pre-rendered). Reuses the SAME handler -- it detects
                # row mode from data['row'] / action and renders only that
                # occurrence (exact-triple-or-stale), replying
                # render_slice_row_result. Task-dispatched for the same
                # nested-read deadlock reason as render_slice_modal.
                if action == 'render_slice_row':
                    asyncio.create_task(_handle_render_slice_modal(data, websocket))
                    continue

                # SCOPED LIGHTNING ROD over a frozen DOM view (ap:LRSCOPE). The
                # dock is showing an EPHEMERAL captured DOM tree and the user
                # fired a Lightning Rod with the [Scoped] toggle ON, so the
                # search is confined to that on-screen forest, NOT the whole
                # cache root. The frame carries the captured_tree + the opaque
                # lightning selection; the handler filters the forest with the
                # SAME singular predicates (build_tag_predicate /
                # build_search_predicate) via build_selected_subtree_from_forest
                # and composes through the EXISTING _glimpse_dispatch_dom_capture
                # machinery (kind='dom_capture' -- an EPHEMERAL, non-durable
                # artifact that the client's provenance adapter must NEVER
                # launder into a RenderProjectionSpec). Task-dispatched for
                # uniformity with the sibling modal handlers (and so a future
                # nested read cannot deadlock the pump). See
                # _handle_render_lightning_dom_capture.
                if action == 'render_lightning_dom_capture':
                    asyncio.create_task(_handle_render_lightning_dom_capture(data, websocket))
                    continue

                # List CARTO_REFRESH jobs (for async F12 status in the GLIMPSE widget)
                if action == 'carto_list_jobs':
                    try:
                        jobs = _scan_carto_job_files()

                        await websocket.send(
                            json.dumps(
                                {
                                    "action": "carto_list_jobs_result",
                                    "success": True,
                                    "jobs": jobs,
                                }
                            )
                        )
                    except Exception as e:
                        log_event(
                            f"carto_list_jobs handler error: {e}",
                            "WS_HANDLER",
                        )
                        try:
                            await websocket.send(
                                json.dumps(
                                    {
                                        "action": "carto_list_jobs_result",
                                        "success": False,
                                        "error": str(e),
                                    }
                                )
                            )
                        except Exception:
                            # Best-effort only; do not crash the handler on error reporting
                            pass
                    continue

                # Manual cleanup: clear terminal CARTO job history from the Workflowy widget.
                # Preserves active jobs (queued/running/waiting/pending/cancelling) but
                # removes failed / completed_with_warnings / completed / cancelled records
                # plus their logs and per-job folders.
                if action == 'carto_clear_job_history':
                    try:
                        result = _clear_carto_job_history()
                        await websocket.send(
                            json.dumps(
                                {
                                    "action": "carto_clear_job_history_result",
                                    **result,
                                }
                            )
                        )
                    except Exception as e:
                        log_event(
                            f"carto_clear_job_history handler error: {e}",
                            "WS_HANDLER",
                        )
                        try:
                            await websocket.send(
                                json.dumps(
                                    {
                                        "action": "carto_clear_job_history_result",
                                        "success": False,
                                        "error": str(e),
                                    }
                                )
                            )
                        except Exception:
                            pass
                    continue

                # CANCEL a CARTO_REFRESH job (from Workflowy UUID widget)
                if action == 'carto_cancel_job':
                    try:
                        from pathlib import Path
                        import json as json_module  # type: ignore[redefined-builtin]
                        from datetime import datetime as _dt  # local alias

                        job_id = data.get('job_id')
                        if not job_id:
                            await websocket.send(
                                json.dumps(
                                    {
                                        "action": "carto_cancel_job_result",
                                        "success": False,
                                        "error": "Missing job_id in carto_cancel_job payload.",
                                    }
                                )
                            )
                            continue

                        # BUGFIX: use the SAME jobs directory the spawners and
                        # the status scanner use (_get_carto_jobs_base_dir ->
                        # workflowy_nexus config OR the portable per-user
                        # fallback under %LOCALAPPDATA%/workflowy-mcp). The old
                        # hardcoded server_dir/temp/cartographer_jobs path does
                        # NOT exist in the installed/portable layout, so cancel
                        # globbed an empty/missing dir, never found the job, and
                        # silently returned 'CARTO job not found' -> the Cancel
                        # button appeared to do nothing. (Pre-existing bug,
                        # unrelated to the broker; surfaced during multi-server
                        # testing.)
                        carto_jobs_base = _get_carto_jobs_base_dir()
                        base_dir = Path(carto_jobs_base)
                        found = False

                        if base_dir.exists():
                            for job_path in base_dir.glob("*.json"):
                                try:
                                    with job_path.open("r", encoding="utf-8") as jf:
                                        carto_job = json_module.load(jf)
                                except Exception:  # noqa: BLE001
                                    continue

                                # Only consider CARTO_* jobs; ignore any other JSON artifacts.
                                if not str(carto_job.get("type") or "").startswith("CARTO_"):
                                    continue

                                jid = carto_job.get("id") or job_path.stem
                                if jid != job_id:
                                    continue

                                now_iso = _dt.utcnow().isoformat()
                                carto_job["status"] = "cancelled"
                                carto_job["updated_at"] = now_iso

                                result_summary = carto_job.get("result_summary") or {}
                                carto_job["result_summary"] = result_summary
                                result_summary.setdefault("errors", []).append(
                                    "Cancelled via carto_cancel_job (WebSocket).",
                                )

                                # Guarded merge-write: keeps status='cancelled'
                                # sticky and writes atomically (temp + os.replace)
                                # so a concurrent worker progress/finalize write
                                # cannot clobber this cancel. Never raises.
                                if not merge_write_carto_job_status(str(job_path), carto_job):
                                    await websocket.send(
                                        json.dumps(
                                            {
                                                "action": "carto_cancel_job_result",
                                                "success": False,
                                                "job_id": job_id,
                                                "error": "Failed to update CARTO job file.",
                                            }
                                        )
                                    )
                                    break

                                found = True
                                await websocket.send(
                                    json.dumps(
                                        {
                                            "action": "carto_cancel_job_result",
                                            "success": True,
                                            "job_id": job_id,
                                        }
                                    )
                                )
                                break

                        if not found:
                            await websocket.send(
                                json.dumps(
                                    {
                                        "action": "carto_cancel_job_result",
                                        "success": False,
                                        "job_id": job_id,
                                        "error": "CARTO job not found.",
                                    }
                                )
                            )
                    except Exception as e:
                        log_event(
                            f"carto_cancel_job handler error: {e}",
                            "WS_HANDLER",
                        )
                        try:
                            await websocket.send(
                                json.dumps(
                                    {
                                        "action": "carto_cancel_job_result",
                                        "success": False,
                                        "error": str(e),
                                    }
                                )
                            )
                        except Exception:
                            # Best-effort only; do not crash the handler on error reporting
                            pass
                    continue
                
                # Put all other messages in queue for workflowy_glimpse() to consume
                await _ws_message_queue.put(data)
                log_event(f"Message queued for processing: {action}", "WS_HANDLER")
                
            except json.JSONDecodeError as e:
                log_event(f"Invalid JSON from WebSocket: {e}", "WS_HANDLER")
            except Exception as e:
                log_event(f"WebSocket message error: {e}", "WS_HANDLER")
        
        # If loop exits naturally, connection was closed by client
        log_event("WebSocket client disconnected (connection closed by client)", "WS_HANDLER")
                
    except Exception as e:
        # Capture distinctive close causes for better error reporting on the
        # GLIMPSE client side. Specifically, websockets.exceptions.PayloadTooBig
        # fires when an incoming frame exceeds the server's max_size; if we
        # don't record this, the workflowy_glimpse() caller only sees an
        # opaque asyncio.TimeoutError after its receive-wait deadline. Set
        # the sidechannel before clearing _ws_connection so the caller can
        # observe both the cleared peer AND the actionable reason.
        global _last_ws_close_reason
        exc_name = type(e).__name__
        if exc_name == "PayloadTooBig":
            _last_ws_close_reason = {
                "code": "payload_too_big",
                "detail": str(e),
                "max_size_bytes": _ws_max_size_bytes,
                "at_monotonic": time.monotonic(),
            }
            log_event(
                f"WebSocket connection closed: PayloadTooBig (max_size={_ws_max_size_bytes} bytes): {e}",
                "WS_HANDLER",
            )
        else:
            log_event(f"WebSocket connection closed with error: {e}", "WS_HANDLER")
    finally:
        if _ws_connection == websocket:
            _ws_connection = None
            _ws_message_queue = None
        log_event("WebSocket client cleaned up", "WS_HANDLER")


# @beacon[
#   id=auto-beacon@_ensure_broker_running-xel3,
#   role=⚡ _ensure_broker_running(),
#   slice_labels=f9-f12-handlers,ra-carto-jobs,ra-websocket,nexus--glimpse-extension,nexus--broker,core-v1-keep,
#   kind=ast,
# ]
async def _ensure_broker_running():
    """Best-effort: launch the singleton GLIMPSE broker if it isn't up yet.

    The broker owns ws://127.0.0.1:8765. Every MCP server is a CLIENT of it
    (so multiple MCP servers no longer fight over the port). On startup we
    try to connect; if nothing is listening we spawn `workflowy-glimpse-broker`
    once and let it bind. If two MCP servers race, one broker wins the bind
    and the loser exits cleanly (SystemExit 3) — both MCP servers then just
    connect to the winner. No leader election, no PID files.
    """
    import socket

    host = os.getenv("WORKFLOWY_BROKER_HOST", "127.0.0.1")
    port = int(os.getenv("WORKFLOWY_BROKER_PORT", "8765"))

    # Is something already listening on the broker port?
    try:
        with socket.create_connection((host, port), timeout=0.5):
            return  # Broker (or something) is already up; just connect to it.
    except OSError:
        pass

    # Nothing listening — spawn the broker as a detached child process. We
    # launch the same Python interpreter running this server with `-m
    # workflowy_mcp.broker` so it works regardless of console-script PATH.
    try:
        import subprocess
        creationflags = 0
        if sys.platform == "win32":
            # Detach so the broker outlives this MCP server process and so a
            # console window isn't spawned.
            creationflags = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0) | getattr(
                subprocess, "DETACHED_PROCESS", 0
            )
        # Observability: send the detached broker's stdout+stderr to its log
        # file instead of DEVNULL, so an uncaught crash / traceback / any raw
        # print is captured even though the broker has no visible console.
        # (The broker's own _log() also appends to this same file for normal
        # operational lines.) Fall back to DEVNULL if the log dir is disabled
        # or unwritable, or if opening the file fails for any reason.
        _broker_out = subprocess.DEVNULL
        _broker_log_handle = None
        try:
            from workflowy_mcp.broker_protocol import (
                broker_log_file,
                ensure_log_dir,
            )
            if ensure_log_dir() is not None:
                _broker_log_handle = open(broker_log_file(), "a", encoding="utf-8")
                _broker_out = _broker_log_handle
        except Exception:
            _broker_out = subprocess.DEVNULL
        try:
            subprocess.Popen(
                [sys.executable, "-m", "workflowy_mcp.broker"],
                stdin=subprocess.DEVNULL,
                stdout=_broker_out,
                stderr=subprocess.STDOUT if _broker_out is not subprocess.DEVNULL else subprocess.DEVNULL,
                creationflags=creationflags,
                close_fds=True,
            )
        finally:
            # The child has inherited the fd; this parent handle can be closed.
            if _broker_log_handle is not None:
                try:
                    _broker_log_handle.close()
                except Exception:
                    pass
        log_event("Launched GLIMPSE broker subprocess (none was listening).", "WS_INIT")
    except Exception as e:
        log_event(f"Could not auto-launch GLIMPSE broker: {e}", "WS_INIT")


# @beacon[
#   id=auto-beacon@connect_to_broker-bk01,
#   role=⚡ connect_to_broker(),
#   slice_labels=f9-f12-handlers,ra-carto-jobs,ra-websocket,nexus--glimpse-extension,nexus--broker,core-v1-keep,
#   kind=ast,
# ]
async def connect_to_broker():
    """Connect to the singleton GLIMPSE broker as a CLIENT and serve forever.

    Replaces the legacy `start_websocket_server()` (which bound port 8765
    directly and broke the moment a second MCP server existed). The broker
    now owns the port; this MCP server dials in, performs the `hello role=mcp`
    handshake, and then runs the SAME message-processing loop
    (`websocket_handler`) over the client connection — so GLIMPSE and every
    Pattern-A handler (F12/bulk-apply/uuid-path/carto-jobs/...) work unchanged.

    Reconnects with bounded backoff if the broker restarts or briefly drops.
    """
    try:
        import websockets
    except ImportError:
        log_event("websockets library not installed. WebSocket cache unavailable.", "WS_INIT")
        log_event("Install with: pip install websockets", "WS_INIT")
        return

    # The websockets library defaults max_size to 1 MiB, too small for large
    # as_markdown GLIMPSEs against whole-repo Cartographer maps (~1+ MB JSON).
    # Shared constants live in broker_protocol so the two sides never drift.
    from workflowy_mcp.broker_protocol import (
        MAX_SIZE_BYTES,
        PING_INTERVAL_SECONDS,
        PING_TIMEOUT_SECONDS,
        PROTOCOL_NAME,
        PROTOCOL_VERSION,
        broker_url as _broker_url,
        get_configured_token,
    )

    global _ws_max_size_bytes
    _ws_max_size_bytes = MAX_SIZE_BYTES

    broker_url = _broker_url()

    # Stable-ish identity for this MCP server instance, so the broker can route
    # correlated replies back to exactly this client and log it usefully.
    import uuid as _uuid
    client_id = os.getenv("WORKFLOWY_MCP_CLIENT_ID") or f"mcp-{os.getpid()}-{_uuid.uuid4().hex[:6]}"

    backoff = 1.0
    backoff_max = 15.0
    while True:
        # Make sure a broker exists before each (re)connect attempt.
        await _ensure_broker_running()
        try:
            async with websockets.connect(
                broker_url,
                max_size=_ws_max_size_bytes,
                ping_interval=PING_INTERVAL_SECONDS,
                ping_timeout=PING_TIMEOUT_SECONDS,
            ) as conn:
                log_event(
                    f"Connected to GLIMPSE broker at {broker_url} (client_id={client_id})",
                    "WS_INIT",
                )
                # Handshake: announce ourselves as an MCP client, presenting
                # the protocol identity and (if configured) the shared secret.
                hello = {
                    "action": "hello",
                    "role": "mcp",
                    "client_id": client_id,
                    "protocol": PROTOCOL_NAME,
                    "protocol_version": PROTOCOL_VERSION,
                }
                _tok = get_configured_token()
                if _tok:
                    hello["token"] = _tok
                await conn.send(json.dumps(hello))

                # Handshake-verified probe: wait for a valid hello_ack so we
                # don't mistake an unrelated process squatting on the port for
                # the broker. A rejected/absent ack -> reconnect (don't run the
                # dispatch loop against a non-broker peer).
                try:
                    ack_raw = await asyncio.wait_for(conn.recv(), timeout=5.0)
                    ack = json.loads(ack_raw)
                except (asyncio.TimeoutError, ValueError, TypeError):
                    ack = None
                if not isinstance(ack, dict) or ack.get("type") != "hello_ack":
                    log_event(
                        "Broker handshake failed (no valid hello_ack); reconnecting.",
                        "WS_INIT",
                    )
                    raise OSError("no valid hello_ack from broker")
                if ack.get("accepted") is False:
                    # Most likely a bad/missing shared-secret token.
                    log_event(
                        f"Broker rejected this MCP client: {ack.get('error')} "
                        f"[{ack.get('code')}]",
                        "WS_INIT",
                    )
                    raise OSError(f"broker rejected client: {ack.get('code')}")

                backoff = 1.0  # reset after a successful connect+handshake
                # Reuse the full dispatch loop over this client connection.
                # websocket_handler sets _ws_connection/_ws_message_queue at its
                # top and processes every subsequent inbound frame. (The
                # hello_ack has already been consumed above.)
                await websocket_handler(conn)
                log_event("GLIMPSE broker connection closed; will reconnect.", "WS_INIT")
        except (OSError, asyncio.TimeoutError) as e:
            log_event(f"GLIMPSE broker connect failed ({e}); retrying in {backoff:.0f}s.", "WS_INIT")
        except Exception as e:  # noqa: BLE001 - keep the reconnect loop alive
            log_event(f"GLIMPSE broker client error ({type(e).__name__}: {e}); retrying in {backoff:.0f}s.", "WS_INIT")
        await asyncio.sleep(backoff)
        backoff = min(backoff_max, backoff * 2)


@asynccontextmanager
# @beacon[
#   id=auto-beacon@lifespan-30n8,
#   role=⚡ lifespan(_app: FastMCP),
#   slice_labels=f9-f12-handlers,ra-carto-jobs,ra-websocket,core-v1-keep,
#   kind=ast,
# ]
async def lifespan(_app: FastMCP):  # type: ignore[no-untyped-def]
    """Manage server lifecycle."""
    global _client, _rate_limiter, _ws_server_task, _carto_jobs_watch_task
    global _carto_jobs_tracker_initialized, _carto_job_states
    global _carto_active_cache_jobs, _carto_pending_terminal_cache_jobs

    # Setup
    log_event("Starting WorkFlowy MCP server", "LIFESPAN")

    # Best-effort log hygiene at startup: prune aged-out per-PID server logs
    # (the per-PID workflowy-mcp-server-<pid>.log scheme creates a new file on
    # every MCP-server start, so without this they accumulate without bound)
    # and size-cap the singleton broker log. Never raises.
    try:
        from workflowy_mcp.broker_protocol import gc_logs as _gc_logs
        _gc_logs()
    except Exception:  # noqa: BLE001
        pass

    # Reset detached CARTO watcher state on startup so repeated connector
    # restarts within the same process do not inherit stale in-memory state.
    async with _carto_jobs_lock:
        _carto_jobs_tracker_initialized = False
        _carto_job_states = {}
        _carto_active_cache_jobs = set()
        _carto_pending_terminal_cache_jobs = set()
        _carto_jobs_quiescent_event.set()

    # Load configuration
    config = get_server_config(reload=True)
    setup_logging(config)
    config_meta = get_server_config_meta()
    log_event(
        "Resolved server configuration "
        f"(source={config_meta.get('source')}, path={config_meta.get('config_path')})",
        "LIFESPAN",
    )
    api_config = config.get_api_config()

    # Initialize rate limiter (default 10 req/s)
    _rate_limiter = AdaptiveRateLimiter(
        initial_rate=10.0,
        min_rate=1.0,
        max_rate=100.0,
    )

    # Initialize client
    _client = WorkFlowyClient(api_config)

    log_event(f"WorkFlowy client initialized with base URL: {api_config.base_url}", "LIFESPAN")
    
    # Start WebSocket server in background task
    _ws_server_task = asyncio.create_task(connect_to_broker())
    log_event("WebSocket server task created", "LIFESPAN")

    # Start detached CARTO job watcher (aggregates completion -> final cache refresh)
    _carto_jobs_watch_task = asyncio.create_task(_carto_jobs_watcher_loop())
    log_event("Detached CARTO job watcher task created", "LIFESPAN")

    yield

    # Cleanup
    log_event("Shutting down WorkFlowy MCP server", "LIFESPAN")

    # Cancel detached CARTO job watcher
    if _carto_jobs_watch_task:
        _carto_jobs_watch_task.cancel()
        try:
            await _carto_jobs_watch_task
        except asyncio.CancelledError:
            pass
        log_event("Detached CARTO job watcher stopped", "LIFESPAN")
    
    # Cancel WebSocket server
    if _ws_server_task:
        _ws_server_task.cancel()
        try:
            await _ws_server_task
        except asyncio.CancelledError:
            pass
        log_event("WebSocket server stopped", "LIFESPAN")
    
    if _client:
        await _client.close()
        _client = None
    _rate_limiter = None


# Initialize FastMCP server
mcp = FastMCP(
    "WorkFlowy MCP Server",
    version="0.1.0",
    instructions="MCP server for managing WorkFlowy outlines and nodes",
    lifespan=lifespan,
)


# Claude-Desktop-Windows compatibility shim.
#
# Claude Desktop on Windows ships a JSON-Schema validator that fails to
# compile complex outputSchema definitions containing $defs/$ref (the shape
# FastMCP auto-generates from Python return-type hints). When compilation
# fails the entire tool list is silently dropped from the renderer, and the
# model sees "0 tools available" despite a healthy MCP handshake.
# Anthropic-acknowledged bug: modelcontextprotocol/mcpb#174 (closed as
# "not planned" because the fix belongs in Claude Desktop). Mitigated here
# by stripping outputSchema from every tool before tools/list serialization;
# tools function identically without it. See transforms.py for full rationale.
#
# Version-aware: the FastMCP Transform API exists only on FastMCP 3.x. The
# legacy live install (C:\Temp\workflowy-mcp-vladzima) currently runs
# FastMCP 2.13.x and the apply_* helper silently no-ops there, leaving the
# legacy install behaviorally identical to before. The new venv install at
# the new repo runs FastMCP 3.3.1 and the workaround activates there.
from .transforms import apply_strip_output_schema_workaround  # noqa: E402

apply_strip_output_schema_workaround(mcp)



# In-memory job management for long-running operations (ETCH, NEXUS, etc.)
# @beacon[
#   id=auto-beacon@_start_background_job-6qsa,
#   role=_start_background_job,
#   slice_labels=core-v1-keep,
#   kind=ast,
# ]
async def _start_background_job(
    kind: str,
    payload: dict[str, Any],
    coro_factory: Callable[[str], Awaitable[dict]],
) -> dict:
    # Start a background job and return a lightweight handle.
    global _job_counter, _jobs

    async with _job_lock:
        _job_counter += 1
        job_id = f"{kind}-{_job_counter}"

    _jobs[job_id] = {
        "job_id": job_id,
        "kind": kind,
        "status": "pending",  # pending | running | completed | failed | cancelling
        "payload": payload,
        "result": None,
        "error": None,
        "started_at": datetime.utcnow().isoformat(),
        "finished_at": None,
        "_task": None,  # internal field, not exposed in status
    }

    async def runner() -> None:
        try:
            _jobs[job_id]["status"] = "running"
            result = await coro_factory(job_id)
            _jobs[job_id]["result"] = result
            _jobs[job_id]["status"] = "completed" if result.get("success", True) else "failed"
        except asyncio.CancelledError:
            # Explicit cancellation via mcp_cancel_job
            _jobs[job_id]["error"] = "CancelledError: Job was cancelled by user request"
            _jobs[job_id]["status"] = "failed"
        except Exception as e:  # noqa: BLE001
            _jobs[job_id]["error"] = f"{type(e).__name__}: {e}"
            _jobs[job_id]["status"] = "failed"
        finally:
            _jobs[job_id]["finished_at"] = datetime.utcnow().isoformat()

    task = asyncio.create_task(runner())
    _jobs[job_id]["_task"] = task

    return {
        "success": True,
        "job_id": job_id,
        "status": "started",
        "kind": kind,
    }


# @beacon[
#   id=auto-beacon@_gc_carto_jobs-0oga,
#   role=ƒ _gc_carto_jobs(carto_jobs_base: str, max_age_seconds: int),
#   slice_labels=ra-carto-jobs,core-v1-keep,
#   kind=ast,
# ]
def _gc_carto_jobs(carto_jobs_base: str, max_age_seconds: int = 3600) -> None:
    r"""Garbage-collect old CARTO_REFRESH artifacts (jobs + per-file F12 logs).

    Job GC:
        Any job whose JSON lives under ``carto_jobs_base`` with ``status`` in
        {"completed", "cancelled"} and ``updated_at`` (or ``created_at``)
        older than ``max_age_seconds`` is removed along with its job-level
        log file.

    Per-file F12 GC:
        Additionally removes per-file Cartographer F12 artifacts under the
        configured file-refresh directory (or its portable runtime fallback).

        When their modification time is older than the same age threshold,
        they are pruned. This directory contains, for each F12 run:

            <timestamp>_file_refresh_<shortid>_<basename>.json
            <timestamp>_file_refresh_<shortid>_<basename>.weave_journal.json
            <timestamp>_file_refresh_<shortid>_<basename>.reconcile_debug.log

        We do *not* attempt to tie these back to a specific job_id; they are
        treated as global F12 artifacts and pruned purely by age.

    Refresh-claim GC:
        Additionally removes orphaned per-job terminal-refresh claim files
        under ``<carto_jobs_base>/.refresh_claims/`` (``<job_id>.claim.json``).
        These tiny idempotency markers are created by
        ``_claim_carto_terminal_refresh_jobs`` and were NEVER reaped before:
        the main job-JSON sweep above uses a NON-recursive ``*.json`` glob and
        a ``type``-starts-with-``CARTO_`` filter, neither of which matches a
        claim file (it lives in a subdirectory and has no ``type`` key). This
        age-based sweep is the background backstop; the manual
        ``_clear_carto_job_history`` path now ALSO sweeps them on demand
        (deleting every claim whose owning job is not currently active), so
        claim files no longer accumulate without bound. They are pruned here
        purely by mtime once older than ``max_age_seconds`` — safe because a claim's
        only purpose (deduping the single completion-triggered /nodes-export
        refresh) is fully discharged within seconds of its creation, so an
        hour-old claim is unconditionally finished.

    Failures during GC are silently ignored; this helper is best-effort and
    must never raise. Corrupt or unreadable job files are left in place for
    manual inspection.
    """
    try:
        from pathlib import Path
        from datetime import datetime, timedelta
        import json as json_module  # type: ignore[redefined-builtin]

        now = datetime.utcnow()
        cutoff = now - timedelta(seconds=max_age_seconds)

        # 1) Job JSON + job-level log under carto_jobs_base
        base_path = Path(carto_jobs_base)
        if base_path.exists():
            for job_path in base_path.glob("*.json"):
                try:
                    with job_path.open("r", encoding="utf-8") as jf:
                        job = json_module.load(jf)
                except Exception:  # noqa: BLE001
                    # Leave unreadable/corrupt jobs for manual inspection.
                    continue

                # Only consider CARTO_* jobs; ignore any other JSON artifacts.
                if not str(job.get("type") or "").startswith("CARTO_"):
                    continue

                status = str(job.get("status", "")).lower()
                # GC EXEMPTION (May 2026 expanded): only the two "clean exit"
                # states are eligible for age-based auto-cleanup.
                # - `failed` jobs are exempt (not in the eligible set, so we
                #   `continue` past delete and the file stays).
                # - `completed_with_warnings` jobs are ALSO exempt for the
                #   same reason: the user must be able to come back to a
                #   warning long after the run finished.
                # The eligible set is sourced from the SHARED config vocabulary
                # (CARTO_GC_ELIGIBLE_STATUSES) so the GC and the manual
                # 'Clear job history' button classify job statuses from one
                # source of truth. Deny-by-default falls out for free: any
                # in-flight OR unrecognized/blank/future status is not in the
                # eligible set, so a >1h first-map run is never age-deleted
                # even if it briefly presents a novel status.
                if status not in CARTO_GC_ELIGIBLE_STATUSES:
                    continue

                ts_str = job.get("updated_at") or job.get("created_at")
                if not ts_str:
                    continue

                try:
                    ts = datetime.fromisoformat(str(ts_str))
                except Exception:  # noqa: BLE001
                    continue

                if ts > cutoff:
                    continue

                # Determine associated log path, defaulting to <job_id>.log in the same dir.
                logs_path = job.get("logs_path")
                try:
                    if logs_path:
                        Path(str(logs_path)).unlink(missing_ok=True)
                except Exception:  # noqa: BLE001
                    # Log deletion failures at call site if needed.
                    pass

                # Delete job JSON itself.
                try:
                    job_path.unlink(missing_ok=True)
                except Exception:  # noqa: BLE001
                    pass

                # Delete per-job folder (if present), which may contain F12 file_refresh logs.
                try:
                    jid = job.get("id") or job_path.stem

                    # Mirror the naming used in weave_worker CARTO_REFRESH mode:
                    #   YYYYMMDD-HHMMSS_<job-id>  (falls back to bare job id if needed).
                    job_dir_name = str(jid)
                    created_str = job.get("created_at")
                    if isinstance(created_str, str) and created_str:
                        try:
                            ts = datetime.fromisoformat(str(created_str))
                            prefix = ts.strftime("%Y%m%d-%H%M%S")
                            job_dir_name = f"{prefix}_{jid}"
                        except Exception:  # noqa: BLE001
                            pass

                    job_dir = base_path / job_dir_name
                    if job_dir.exists() and job_dir.is_dir():
                        import shutil
                        shutil.rmtree(job_dir, ignore_errors=True)
                except Exception:  # noqa: BLE001
                    pass

        # 2) Per-file F12 artifacts under temp/cartographer_file_refresh
        try:
            file_refresh_dir = Path(_get_carto_file_refresh_dir())
            if file_refresh_dir.exists():
                for path in file_refresh_dir.iterdir():
                    try:
                        if not path.is_file():
                            continue
                        name = path.name
                        # Guard to only touch Cartographer F12 artifacts.
                        if "_file_refresh_" not in name:
                            continue
                        # JSON source + per-file journal + per-file reconcile debug log.
                        if not (
                            name.endswith(".json")
                            or name.endswith(".weave_journal.json")
                            or name.endswith(".reconcile_debug.log")
                        ):
                            continue

                        mtime = datetime.utcfromtimestamp(path.stat().st_mtime)
                        if mtime > cutoff:
                            continue

                        path.unlink(missing_ok=True)
                    except Exception:  # noqa: BLE001
                        continue
        except Exception:  # noqa: BLE001
            # F12 GC failures must not affect callers.
            pass

        # 3) Orphaned terminal-refresh claim files under .refresh_claims/
        #
        # These ``<job_id>.claim.json`` markers (see
        # _claim_carto_terminal_refresh_jobs) are NOT caught by Phase 1: that
        # sweep uses a non-recursive ``*.json`` glob over carto_jobs_base and
        # filters on a ``CARTO_*`` ``type`` field, while claim files live in
        # the ``.refresh_claims`` subdirectory and carry no ``type`` key. The
        # manual _clear_carto_job_history path shares the same blind spot. So
        # without this phase they accumulate forever. A claim's sole job
        # (deduping the one completion-triggered /nodes-export refresh) is done
        # within seconds of creation, so age-based pruning is unconditionally
        # safe. We mirror the .refresh_claims path resolution used by
        # _carto_refresh_claims_dir (a subdir of carto_jobs_base) WITHOUT
        # creating it, so GC never makes the directory just to scan it.
        try:
            claims_dir = base_path / ".refresh_claims"
            if claims_dir.exists():
                for claim_path in claims_dir.glob("*.claim.json"):
                    try:
                        if not claim_path.is_file():
                            continue
                        mtime = datetime.utcfromtimestamp(claim_path.stat().st_mtime)
                        if mtime > cutoff:
                            continue
                        claim_path.unlink(missing_ok=True)
                    except Exception:  # noqa: BLE001
                        continue
        except Exception:  # noqa: BLE001
            # Claim-file GC failures must not affect callers.
            pass

    except Exception:  # noqa: BLE001
        # Absolutely must not raise from GC; callers treat this as best-effort.
        return


# @beacon[
#   id=auto-beacon@_start_carto_refresh_job-vgpo,
#   role=⚡ _start_carto_refresh_job(root_uuid: str, mode: str),
#   slice_labels=f9-f12-handlers,ra-reconcile,nexus-core-v1,ra-logging,ra-carto-jobs,core-v1-keep,
#   kind=ast,
# ]
async def _start_carto_refresh_job(
    root_uuid: str,
    mode: str,
    extra_job_fields: dict | None = None,
) -> dict:
    """Launch a CARTO_REFRESH job via weave_worker.py as a detached process.

    This mirrors the detached WEAVE worker pattern but targets the
    Cartographer per-file/per-folder F12 refresh path, using job JSON
    files under temp/cartographer_jobs/.

    ``extra_job_fields`` (optional): a dict of additional top-level keys merged
    into the job JSON payload before it is written/launched. Used by F12+4's
    temporary-file regime to pass ``source_path_override`` (the throwaway .md
    the worker should reconcile from) and ``delete_temp_file_after`` (so the
    worker deletes that .md once the reconcile completes). The worker reads
    these keys from the job JSON; they are ignored by ordinary F12+1 refreshes.
    """
    import os
    import sys as _sys
    import subprocess
    from datetime import datetime as _dt
    import json as json_module
    from uuid import uuid4 as _uuid4

    if mode not in ("file", "folder"):
        return {
            "success": False,
            "error": f"Invalid mode {mode!r}; expected 'file' or 'folder'.",
        }

    carto_jobs_base = _get_carto_jobs_base_dir()
    os.makedirs(carto_jobs_base, exist_ok=True)

    # Opportunistic GC of old completed/cancelled CARTO_REFRESH jobs.
    _gc_carto_jobs(carto_jobs_base)

    now_dt = _dt.utcnow()
    now = now_dt.isoformat()
    job_id = f"carto-refresh-{mode}-{_uuid4().hex[:8]}"
    ts_prefix = now_dt.strftime("%Y%m%d-%H%M%S")
    filename_prefix = f"{ts_prefix}_{job_id}"
    job_file = os.path.join(carto_jobs_base, f"{filename_prefix}.json")
    log_file = os.path.join(carto_jobs_base, f"{filename_prefix}.log")

    job_payload = {
        "id": job_id,
        "type": "CARTO_REFRESH",
        "mode": mode,
        "root_uuid": root_uuid,
        "status": "queued",
        "cache_refresh_required": True,
        "created_at": now,
        "updated_at": now,
        "progress": {
            "total_files": 1 if mode == "file" else 0,
            "completed_files": 0,
            "current_file": None,
            "current_phase": None,
        },
        "result_summary": {
            "files_refreshed": 0,
            "files_deleted": 0,
            "errors": [],
        },
        "error": None,
        "logs_path": log_file,
    }

    # Merge optional extra fields (e.g. F12+4's source_path_override /
    # delete_temp_file_after) into the job payload. We never let these clobber
    # the structural keys above (id/type/mode/root_uuid/status/...); only
    # additive keys are honored.
    if extra_job_fields:
        _reserved = {
            "id", "type", "mode", "root_uuid", "status", "created_at",
            "updated_at", "progress", "result_summary", "error", "logs_path",
            "pid",
        }
        for _k, _v in extra_job_fields.items():
            if _k in _reserved:
                continue
            job_payload[_k] = _v

    try:
        with open(job_file, "w", encoding="utf-8") as jf:
            json_module.dump(job_payload, jf, indent=2)
    except Exception as e:  # noqa: BLE001
        return {
            "success": False,
            "error": f"Failed to write CARTO job file '{job_file}': {e}",
        }

    # Locate weave_worker.py (sibling of this server.py)
    worker_script = os.path.join(os.path.dirname(__file__), "weave_worker.py")
    worker_script = os.path.abspath(worker_script)
    if not os.path.exists(worker_script):
        return {
            "success": False,
            "error": f"weave_worker.py not found: {worker_script}",
        }

    client = get_client()

    # Environment similar to detached WEAVE worker
    env = os.environ.copy()
    try:
        api_key = client.config.api_key.get_secret_value()
    except Exception:  # noqa: BLE001
        api_key = env.get("WORKFLOWY_API_KEY", "")
    if not api_key:
        return {
            "success": False,
            "error": "WORKFLOWY_API_KEY not configured for CARTO_REFRESH",
        }

    env["WORKFLOWY_API_KEY"] = api_key
    # NEXUS_RUNS_BASE is only used for WEAVE, but safe to pass through here as well.
    env.setdefault("NEXUS_RUNS_BASE", str(get_nexus_runs_base_dir()))

    cmd = [
        _sys.executable,
        worker_script,
        "--mode",
        "carto_refresh",
        "--carto-job-file",
        job_file,
        "--dry-run",
        "false",
    ]

    try:
        log_handle = open(log_file, "w", encoding="utf-8")
    except Exception as e:  # noqa: BLE001
        return {
            "success": False,
            "error": f"Failed to open CARTO log file '{log_file}': {e}",
        }

    log_event(
        f"Launching CARTO_REFRESH worker for {mode} root={root_uuid}, job_id={job_id}, log={log_file}",
        "CARTO",
    )

    try:
        process = subprocess.Popen(
            cmd,
            env=env,
            creationflags=subprocess.CREATE_NEW_PROCESS_GROUP
            if _sys.platform == "win32"
            else 0,
            start_new_session=True if _sys.platform != "win32" else False,
            stdin=subprocess.DEVNULL,
            stdout=log_handle,
            stderr=subprocess.STDOUT,
        )
        pid = process.pid
        log_event(
            f"CARTO_REFRESH worker detached: PID={pid}, job_id={job_id}",
            "CARTO",
        )

        # Update job file with PID
        job_payload["pid"] = pid
        job_payload["updated_at"] = _dt.utcnow().isoformat()
        try:
            with open(job_file, "w", encoding="utf-8") as jf:
                json_module.dump(job_payload, jf, indent=2)
        except Exception as e:  # noqa: BLE001
            log_event(
                f"WARNING: Failed to update CARTO job file with pid: {e}",
                "CARTO",
            )

        return {
            "success": True,
            "job_id": job_id,
            "pid": pid,
            "detached": True,
            "mode": "carto_refresh",
            "root_uuid": root_uuid,
            "job_file": job_file,
            "log_file": log_file,
            "note": "CARTO_REFRESH worker detached - survives MCP restart.",
        }
    except Exception as e:  # noqa: BLE001
        log_event(f"Failed to launch CARTO_REFRESH worker: {e}", "CARTO")
        return {
            "success": False,
            "error": f"Failed to launch CARTO_REFRESH worker: {e}",
        }


# @beacon[
#   id=auto-beacon@_start_carto_markdown_generate_job,
#   role=⚡ _start_carto_markdown_generate_job(root_uuid: str),
#   slice_labels=f9-f12-handlers,ra-reconcile,nexus-core-v1,ra-logging,ra-carto-jobs,ra-bulk-visible-apply,nexus-md-header-path,carto-rev-markdown-full,core-v1-keep,
#   kind=ast,
# ]
async def _start_carto_markdown_generate_job(root_uuid: str) -> dict:
    """Launch a MARKDOWN_GENERATE (F12+3) job via weave_worker.py as a detached process.

    This mirrors _start_carto_refresh_job exactly but targets the F12+3 8-phase
    pipeline (bulk-apply tags + write Markdown + reapply beacons + post-flight
    refresh). The pipeline body lives in markdown_generate_pipeline.py and is
    invoked by weave_worker.py's `markdown_generate` mode.

    Architecture rationale: see Workflowy doc node
        "4 CARTO BACKGROUND WORKERS & CACHE QUIESCENCE"
    Specifically the section " History: why F12+3 was originally broken".

    Originally F12+3 ran inline on the MCP foreground event loop, blocking
    everything for 5-10 minutes per invocation. This launcher restores the
    detached-worker pattern and frees the event loop.
    """
    import os
    import sys as _sys
    import subprocess
    from datetime import datetime as _dt
    import json as json_module
    from uuid import uuid4 as _uuid4

    carto_jobs_base = _get_carto_jobs_base_dir()
    os.makedirs(carto_jobs_base, exist_ok=True)

    # Opportunistic GC of old completed/cancelled CARTO jobs.
    _gc_carto_jobs(carto_jobs_base)

    now_dt = _dt.utcnow()
    now = now_dt.isoformat()
    job_id = f"carto-markdown-generate-{_uuid4().hex[:8]}"
    ts_prefix = now_dt.strftime("%Y%m%d-%H%M%S")
    filename_prefix = f"{ts_prefix}_{job_id}"
    job_file = os.path.join(carto_jobs_base, f"{filename_prefix}.json")
    log_file = os.path.join(carto_jobs_base, f"{filename_prefix}.log")

    job_payload = {
        "id": job_id,
        "type": "CARTO_MARKDOWN_GENERATE",
        "mode": "file",
        "root_uuid": root_uuid,
        "status": "queued",
        "cache_refresh_required": True,
        "created_at": now,
        "updated_at": now,
        "progress": {
            "total_files": 1,
            "completed_files": 0,
            "current_file": None,
            "current_phase": "queued",
            "nodes_created": 0,
            "nodes_updated": 0,
            "nodes_moved": 0,
            "nodes_deleted": 0,
        },
        "result_summary": {
            "errors": [],
        },
        "error": None,
        "logs_path": log_file,
    }

    try:
        with open(job_file, "w", encoding="utf-8") as jf:
            json_module.dump(job_payload, jf, indent=2)
    except Exception as e:  # noqa: BLE001
        return {
            "success": False,
            "error": f"Failed to write MARKDOWN_GENERATE job file '{job_file}': {e}",
        }

    # Locate weave_worker.py (sibling of this server.py)
    worker_script = os.path.join(os.path.dirname(__file__), "weave_worker.py")
    worker_script = os.path.abspath(worker_script)
    if not os.path.exists(worker_script):
        return {
            "success": False,
            "error": f"weave_worker.py not found: {worker_script}",
        }

    client = get_client()

    # Environment similar to detached CARTO_REFRESH worker.
    env = os.environ.copy()
    try:
        api_key = client.config.api_key.get_secret_value()
    except Exception:  # noqa: BLE001
        api_key = env.get("WORKFLOWY_API_KEY", "")
    if not api_key:
        return {
            "success": False,
            "error": "WORKFLOWY_API_KEY not configured for MARKDOWN_GENERATE",
        }

    env["WORKFLOWY_API_KEY"] = api_key
    # NEXUS_RUNS_BASE is only used for WEAVE modes; safe to pass through.
    env.setdefault("NEXUS_RUNS_BASE", str(get_nexus_runs_base_dir()))

    cmd = [
        _sys.executable,
        worker_script,
        "--mode",
        "markdown_generate",
        "--carto-job-file",
        job_file,
        "--dry-run",
        "false",
    ]

    try:
        log_handle = open(log_file, "w", encoding="utf-8")
    except Exception as e:  # noqa: BLE001
        return {
            "success": False,
            "error": f"Failed to open MARKDOWN_GENERATE log file '{log_file}': {e}",
        }

    log_event(
        f"Launching MARKDOWN_GENERATE worker for root={root_uuid}, job_id={job_id}, log={log_file}",
        "CARTO",
    )

    try:
        process = subprocess.Popen(
            cmd,
            env=env,
            creationflags=subprocess.CREATE_NEW_PROCESS_GROUP
            if _sys.platform == "win32"
            else 0,
            start_new_session=True if _sys.platform != "win32" else False,
            stdin=subprocess.DEVNULL,
            stdout=log_handle,
            stderr=subprocess.STDOUT,
        )
        pid = process.pid
        log_event(
            f"MARKDOWN_GENERATE worker detached: PID={pid}, job_id={job_id}",
            "CARTO",
        )

        # Update job file with PID.
        job_payload["pid"] = pid
        job_payload["updated_at"] = _dt.utcnow().isoformat()
        try:
            with open(job_file, "w", encoding="utf-8") as jf:
                json_module.dump(job_payload, jf, indent=2)
        except Exception as e:  # noqa: BLE001
            log_event(
                f"WARNING: Failed to update MARKDOWN_GENERATE job file with pid: {e}",
                "CARTO",
            )

        return {
            "success": True,
            "job_id": job_id,
            "pid": pid,
            "detached": True,
            "mode": "markdown_generate",
            "root_uuid": root_uuid,
            "job_file": job_file,
            "log_file": log_file,
            "note": "MARKDOWN_GENERATE worker detached - survives MCP restart.",
        }
    except Exception as e:  # noqa: BLE001
        log_event(f"Failed to launch MARKDOWN_GENERATE worker: {e}", "CARTO")
        return {
            "success": False,
            "error": f"Failed to launch MARKDOWN_GENERATE worker: {e}",
        }


# @beacon[
#   id=auto-beacon@_read_carto_job_payload-anbm,
#   role=_read_carto_job_payload,
#   slice_labels=core-v1-keep,
#   kind=ast,
# ]
def _read_carto_job_payload(job_file: str) -> dict[str, Any] | None:
    try:
        with open(job_file, "r", encoding="utf-8") as jf:
            return json.load(jf)
    except Exception:
        return None


# @beacon[
#   id=auto-beacon@_write_carto_job_payload-okri,
#   role=_write_carto_job_payload,
#   slice_labels=core-v1-keep,
#   kind=ast,
# ]
def _write_carto_job_payload(job_file: str, payload: dict[str, Any]) -> bool:
    # Funnel through the shared guarded merge-write so a terminal user-intent
    # status already on disk (esp. 'cancelled') is never clobbered by a later
    # progress/finalize write from this process or the detached worker. The
    # helper re-reads the on-disk job, keeps cancelled/failed sticky, and writes
    # atomically (temp + os.replace). It never raises, so this wrapper keeps its
    # bool return contract unchanged.
    ok = merge_write_carto_job_status(job_file, payload)
    if not ok:
        log_event(f"Failed to write CARTO job file {job_file}", "CARTO")
    return ok


# @beacon[
#   id=auto-beacon@_append_carto_job_log-mtv6,
#   role=_append_carto_job_log,
#   slice_labels=core-v1-keep,
#   kind=ast,
# ]
def _append_carto_job_log(log_file: str | None, message: str) -> None:
    if not log_file:
        return
    try:
        ts = datetime.utcnow().isoformat()
        with open(log_file, "a", encoding="utf-8") as lf:
            lf.write(f"[{ts}] {message}\n")
    except Exception as e:  # noqa: BLE001
        log_event(f"Failed to append CARTO log {log_file}: {e}", "CARTO")


# @beacon[
#   id=auto-beacon@_carto_job_cancel_requested-f9gz,
#   role=_carto_job_cancel_requested,
#   slice_labels=core-v1-keep,
#   kind=ast,
# ]
def _carto_job_cancel_requested(job_file: str) -> bool:
    payload = _read_carto_job_payload(job_file)
    if not isinstance(payload, dict):
        return False
    return str(payload.get("status") or "") == "cancelled"


# @beacon[
#   id=auto-beacon@_note_has_path_or_root_header-hpys,
#   role=_note_has_path_or_root_header,
#   slice_labels=core-v1-keep,
#   kind=ast,
# ]
def _note_has_path_or_root_header(note_str: str | None) -> bool:
    for line in str(note_str or "").splitlines():
        stripped = line.strip()
        if stripped.startswith("Path:") or stripped.startswith("Root:"):
            return True
    return False


# @beacon[
#   id=auto-beacon@_is_folder_like_node_name-9lm9,
#   role=_is_folder_like_node_name,
#   slice_labels=core-v1-keep,
#   kind=ast,
# ]
def _is_folder_like_node_name(name: str | None) -> bool:
    return str(name or "").strip().startswith("📂")


# @beacon[
#   id=auto-beacon@_cartographer_header_info-v1kh,
#   role=_cartographer_header_info,
#   slice_labels=core-v1-keep,
#   kind=ast,
# ]
def _cartographer_header_info(note_str: str | None) -> tuple[str, bool]:
    first_header = ""
    has_line_count = False
    for line in str(note_str or "").splitlines():
        stripped = line.strip()
        if not stripped:
            continue
        if not first_header and (stripped.startswith("Path:") or stripped.startswith("Root:")):
            first_header = stripped
        if stripped.startswith("LINE COUNT:"):
            has_line_count = True
    return first_header, has_line_count


# @beacon[
#   id=auto-beacon@_path_header_looks_like_file-0874,
#   role=_path_header_looks_like_file,
#   slice_labels=core-v1-keep,
#   kind=ast,
# ]
def _path_header_looks_like_file(first_header: str, name_text: str | None) -> bool:
    """Mirror of the extension-side pathHeaderLooksLikeFile heuristic.

    Manual file nodes (created directly in Workflowy before any Cartographer
    refresh) may not yet have a LINE COUNT: header. If the Path: value (or
    the visible node name) clearly ends with a filename extension, treat the
    target as a FILE node so bulk-apply can walk into it.

    This matches the JS-side classifier in glimpse-cache-client.js so the
    server's bulk-apply grouping agrees with the extension's F12 popup
    file-vs-folder classification.
    """
    header = str(first_header or "").strip()
    if not header.startswith("Path:"):
        return False

    path_value = header[len("Path:"):].strip()
    # Strip surrounding single/double quotes if present.
    if len(path_value) >= 2 and path_value[0] in ("'", '"') and path_value[-1] == path_value[0]:
        path_value = path_value[1:-1].strip()

    if not path_value or path_value == "." or path_value.endswith("/") or path_value.endswith("\\"):
        return False

    lower_path = path_value.lower()
    lower_name = str(name_text or "").strip().lower()

    # Heuristic 1: Path: value clearly looks like .../filename.ext
    if re.search(r"(^|[\\/])[^\\/]+\.[^\\/.\s]+$", lower_path):
        return True
    # Heuristic 2: visible node name ends with a filename extension
    if re.search(r"\.[a-z0-9_-]+$", lower_name):
        return True
    return False


# @beacon[
#   id=auto-beacon@_is_file_like_payload_node-hvpx,
#   role=_is_file_like_payload_node,
#   slice_labels=core-v1-keep,
#   kind=ast,
# ]
def _is_file_like_payload_node(node: dict[str, Any]) -> bool:
    first_header, has_line_count = _cartographer_header_info(node.get("note"))
    if not first_header.startswith("Path:"):
        return False
    if has_line_count:
        return True
    # Manually-created file nodes (e.g. Obsidian-style Markdown 99-files) often
    # have a Path: header but no LINE COUNT: line because they were never
    # F12-refreshed. Fall back to the extension's filename-extension heuristic.
    return _path_header_looks_like_file(first_header, node.get("name"))


# @beacon[
#   id=auto-beacon@_is_folder_like_payload_node-6331,
#   role=_is_folder_like_payload_node,
#   slice_labels=core-v1-keep,
#   kind=ast,
# ]
def _is_folder_like_payload_node(node: dict[str, Any]) -> bool:
    first_header, has_line_count = _cartographer_header_info(node.get("note"))
    if first_header.startswith("Root:"):
        return True
    if first_header.startswith("Path:") and not has_line_count:
        # Same fallback as _is_file_like_payload_node: if the Path: value
        # clearly looks like a filename, classify as FILE rather than FOLDER.
        if _path_header_looks_like_file(first_header, node.get("name")):
            return False
        return True
    return False


# @beacon[
#   id=bulk-visible-apply@_normalize_bulk_visible_compare_text,
#   role=ƒ _normalize_bulk_visible_compare_text(text),
#   slice_labels=f9-f12-handlers,ra-reconcile,ra-bulk-visible-apply,ra-workflowy-cache,carto-rev-markdown-quick,carto-rev-markdown-full,core-v1-keep,nexus--tags,
#   kind=ast,
#   comment=Whitens visible-DOM vs cache text for spurious-UPDATE detection in F12 bulk-apply pre-pass; tied to F12+3 timeout investigation,
# ]
def _normalize_bulk_visible_compare_text(text: str | None) -> str:
    s = str(text or "")
    try:
        import importlib
        cartographer = importlib.import_module("nexus_map_codebase")
        normalizer = getattr(cartographer, "whiten_text_for_header_compare", None)
        if callable(normalizer):
            s = normalizer(s)
    except Exception:
        s = "".join(ch for ch in s if not ch.isspace())
    # For dirty detection, ignore beacon decoration that may lag visual refresh.
    s = s.replace("🔱", "")
    return s


# @beacon[
#   id=bulk-visible-apply@_visible_node_differs_from_cache,
#   role=ƒ _visible_node_differs_from_cache(node, nodes_by_id_cache),
#   slice_labels=f9-f12-handlers,ra-reconcile,ra-bulk-visible-apply,ra-workflowy-cache,carto-rev-markdown-quick,carto-rev-markdown-full,core-v1-keep,nexus--tags,
#   kind=ast,
#   comment=Helper that compares visible Workflowy DOM against /nodes-export cache; deliberately NOT used as bulk-apply pre-filter (see comment in _collect_bulk_visible_apply_groups). Always returned True after refresh and caused F12+2 nothing-happens bug.,
# ]
def _visible_node_differs_from_cache(node: dict[str, Any], nodes_by_id_cache: dict[str, dict[str, Any]]) -> bool:
    node_id = str(node.get("id") or "").strip()
    if not node_id:
        return True
    cached = nodes_by_id_cache.get(node_id)
    if not isinstance(cached, dict):
        return True

    visible_name = _normalize_bulk_visible_compare_text(node.get("name"))
    visible_note = _normalize_bulk_visible_compare_text(node.get("note"))
    cached_name = _normalize_bulk_visible_compare_text(cached.get("name") or cached.get("nm"))
    cached_note = _normalize_bulk_visible_compare_text(cached.get("note") or cached.get("no"))

    return visible_name != cached_name or visible_note != cached_note


# @beacon[
#   id=bulk-visible-apply@_is_bulk_visible_apply_candidate,
#   role=ƒ _note_has_real_beacon_metadata_block(note: str),
#   slice_labels=f9-f12-handlers,ra-reconcile,ra-bulk-visible-apply,ra-carto-jobs,carto-rev-markdown-quick,carto-rev-markdown-full,core-v1-keep,nexus--tags,
#   kind=ast,
#   comment=Bulk-apply candidate filter for F12+3 step [3] pre-pass. Tightened May 2026 to require either an existing BEACON block OR trailing #tags - excludes plain MD_PATH-only heading nodes that cannot possibly need a disk write.,
# ]
def _note_has_real_beacon_metadata_block(note: str) -> bool:
    """Return True iff a Workflowy note contains a real BEACON metadata block.

    Do NOT use a raw substring test for "BEACON (". Long Markdown files can
    legitimately contain heading text such as "## BEACON (MD AST)" inside
    MD_PATH lines or body prose. Those are not Cartographer metadata blocks
    and must not make F12+2 treat a plain heading as a beacon candidate.

    A real cached Cartographer BEACON metadata block has a header line
    (``BEACON (...)``) followed by canonical metadata lines, especially a
    non-empty ``id:`` line. A human-authored note may also contain prose or
    examples like::

        The block looks like:
        AST_QUALNAME: Foo.bar
        BEACON (AST)
        ...

    That standalone example line is NOT a metadata block and must not make
    the bulk-apply candidate filter process an otherwise untagged node.
    """
    if not isinstance(note, str):
        return False

    metadata_prefixes = (
        "id:",
        "role:",
        "slice_labels:",
        "kind:",
        "comment:",
        "comments:",
        "show_span:",
    )
    lines = note.splitlines()

    for i, line in enumerate(lines):
        stripped = line.strip()
        if not stripped.startswith("BEACON ("):
            continue

        saw_metadata = False
        saw_id = False

        for following in lines[i + 1 :]:
            s = following.strip()

            # Generated metadata blocks can contain occasional blank lines;
            # blanks alone do not prove or disprove the block.
            if not s:
                continue

            # Markdown notes may put a separator after the generated BEACON
            # block. If we reached it before seeing id:, this header was not a
            # complete real metadata block.
            if s == "---":
                break

            if any(s.startswith(prefix) for prefix in metadata_prefixes):
                saw_metadata = True
                if s.startswith("id:") and s.split(":", 1)[1].strip():
                    saw_id = True
                continue

            # First non-metadata content/prose line ends this candidate block.
            break

        if saw_metadata and saw_id:
            return True

    return False


# @beacon[
#   id=auto-beacon@_name_has_trailing_tag,
#   role=ƒ _name_has_trailing_tag(name: str),
#   slice_labels=ra-bulk-visible-apply,carto-rev-markdown-quick,carto-rev-markdown-full,core-v1-keep,nexus--tags,
#   kind=ast,
#   comment=Universal trailing-#tag detector shared by Class 1 (AST_QUALNAME) and Class 3 (MD_PATH) of the bulk-visible-apply candidate filter. Same shape recognized by split_name_and_tags.,
# ]
def _name_has_trailing_tag(name: str) -> bool:
    """Return True iff the last whitespace-delimited token of *name* starts with '#'.

    This matches the tag convention enforced by ``split_name_and_tags``:
    trailing tokens like ``#foo`` / ``#foo-bar`` at the end of a Workflowy
    node's NAME field are the canonical user-facing source of truth for
    whether a beacon should exist on disk for that node.

    Only the trailing (last) token is inspected. A name like
    ``"#foo middle text"`` is treated as having NO trailing tag, because
    the last token (``"text"``) does not start with '#'.
    """
    if not isinstance(name, str):
        return False
    for token in reversed(name.split()):
        if token.startswith("#"):
            return True
        # First non-tag token from the right ⇒ no trailing tags present.
        return False
    return False


# @beacon[
#   id=auto-beacon@_is_bulk_visible_apply_candidate-zg0t,
#   role=ƒ _is_bulk_visible_apply_candidate(node),
#   slice_labels=ra-bulk-visible-apply,carto-rev-markdown-quick,carto-rev-markdown-full,core-v1-keep,nexus--tags,
#   kind=ast,
#   comment=Bulk-visible-apply candidate filter. Class 1 (AST) and Class 3 (Markdown) both require a trailing #tag when no BEACON metadata block is present in the note. Class 2 admits any node whose note already carries a real BEACON block. See May 18 2026 archaeological-dig commentary for the full reasoning (new-paradigm name-tag-as-source-of-truth).,
# ]
def _is_bulk_visible_apply_candidate(node: dict[str, Any]) -> bool:
    """Return True iff this node could plausibly need a disk-side beacon update.

    Three eligibility classes are admitted, in this order:

    1. **Existing BEACON block in note** (Class 2 below) — the node already
       has a beacon attached on disk; the slow path may need to UPDATE or
       DELETE it. The cached BEACON block in the NOTE is the record of
       what F12+1 last ingested from disk; its presence is sufficient to
       guarantee that the slow path has real work to do (or to validate
       against).
    2. **AST_QUALNAME node WITH trailing #tag in name** (Class 1 below) —
       a Python / JS / TS / Vue / TSX / JSX AST node mapped by
       Cartographer whose Workflowy NAME has a trailing ``#tag``. The
       slow path may need to CREATE a beacon on disk. ``AST_QUALNAME:``
       is the universal AST anchor emitted by Cartographer across all
       AST-bearing languages, so a single check covers them all. SQL,
       shell, and YAML files do not have AST beacons (SPAN only), so they
       never carry ``AST_QUALNAME:`` and are not affected by this class.
    3. **MD_PATH heading WITH trailing #tag in name** (Class 3 below) — a
       Markdown heading whose Workflowy NAME has a trailing ``#tag``. The
       slow path may need to CREATE a beacon on disk.

    A node that has no BEACON metadata block in its note AND no trailing
    ``#tag`` in its name is intentionally NOT a candidate: under the
    current paradigm there is no semantic reason it would need any
    disk-side beacon work.

    Paradigm history (see May 18 2026 archaeological-dig commentary)
    ----------------------------------------------------------------
    Months ago the Cartographer system treated the BEACON metadata block
    inside the Workflowy note as the canonical source of truth for tag
    state, and users were expected to add/remove tags by editing that
    block directly. Under that paradigm the language helpers grew a
    Case 1c orphan-cleanup branch that, for any node with no BEACON
    block and no trailing ``#tag``, would re-parse the on-disk file
    looking for stale beacon blocks to delete.

    The system has since moved to a name-#tag-as-source-of-truth
    paradigm: the trailing ``#tag`` in the Workflowy NAME field is the
    canonical user-facing control, the BEACON metadata block is a
    read-only record of the last F12+1 ingest, and orphan cleanup is
    no longer a user-driven scenario. F12+1's full-file reconcile is
    the catch-all for any residual stale on-disk beacon blocks.

    Accordingly, excluding ``(no BEACON, no trailing #tag)`` nodes here
    is not a forfeit — it is alignment of this filter with the current
    paradigm. The previous Markdown-only optimization (commit ``e5de88b``,
    May 1 2026) made the same change for Class 3; this is the symmetric
    application to Class 1.

    Performance impact
    ------------------
    For the Jim Markdown file (614 MD_PATH-bearing nodes, 180
    beacon-bearing) Class 3 alone dropped the candidate count from
    614 → 180 — a 3.4× reduction. The Class 1 symmetry eliminates the
    parallel ``success=False op='noop'`` ERROR flood for plain
    untagged Python / JS / TS AST nodes that previously reached the
    slow path and consumed cycles in Case 1c.
    """
    if _is_file_like_payload_node(node):
        return False
    if _is_folder_like_payload_node(node):
        return False
    note = str(node.get("note") or "")
    name = str(node.get("name") or "")

    # Class 2 (checked first): already-beaconed node — always a candidate.
    # IMPORTANT: require a real metadata line, not just the substring
    # "BEACON (" somewhere in MD_PATH/body text. A heading literally named
    # "## BEACON (MD AST)" otherwise poisons every descendant's MD_PATH and
    # creates false-positive F12+2 candidates that helper-noop noisily.
    if _note_has_real_beacon_metadata_block(note):
        return True

    # Class 1: AST node (Python / JS / TS / Vue / TSX / JSX) WITH a trailing
    # #tag in the name — may need beacon CREATE. AST_QUALNAME: is the
    # universal Cartographer AST marker across all AST-bearing languages,
    # so a single check covers them all. SQL / shell / YAML do not emit
    # AST_QUALNAME: (SPAN-only beacons) and are unaffected.
    #
    # Under the new paradigm (BEACON block is not user-editable; trailing
    # #tag is the source of truth), an AST node with no BEACON block and
    # no trailing #tag has no work to do — the slow path on such a node
    # would only enter the obsolete Case 1c orphan-cleanup branch. See
    # the May 18 2026 archaeological-dig commentary for the full history.
    if "AST_QUALNAME:" in note and _name_has_trailing_tag(name):
        return True

    # Class 3: Markdown heading WITH a trailing #tag — may need beacon
    # CREATE. Plain MD_PATH-only heading without tags is NOT a candidate
    # (same new-paradigm reasoning as Class 1 above).
    if "MD_PATH:" in note and _name_has_trailing_tag(name):
        return True

    return False


# @beacon[
#   id=bulk-visible-apply@_node_name_tags_match_beacon_block_in_note,
#   role=ƒ _node_name_tags_match_beacon_block_in_note(candidate),
#   slice_labels=f9-f12-handlers,ra-bulk-visible-apply,ra-workflowy-cache,carto-rev-markdown-quick,carto-rev-markdown-full,core-v1-keep,nexus--tags,
#   kind=ast,
#   comment=Bulk-apply pre-filter for F12+3 step [3]. Detects nodes whose name #tags + decoration-stripped base text already match the BEACON (MD AST) block in their own note and skips them - avoiding the ~480ms-per-call cost of update_beacon_from_node_markdown's full MarkdownIt parse on a fully-synced file.,
# ]
def _node_name_tags_match_beacon_block_in_note(candidate: dict[str, Any]) -> bool:
    """Return True iff the node's NAME #tags + base text already match the
    BEACON (MD AST) block embedded in the node's NOTE.

    What this function actually checks
    ----------------------------------
    A purely intra-node, text-only equality between two pieces of cached
    data on the SAME Workflowy node:

      - The trailing '#tag1 #tag2 ...' tokens in the node's NAME, AND
      - The 'slice_labels:' line inside the BEACON (MD AST) block in the
        node's NOTE, AND
      - The decoration-stripped (i.e. without the 'trident' marker)
        leading text of the NAME, AND
      - The 'role:' line inside the BEACON (MD AST) block in the NOTE.

    NO disk access. NO MarkdownIt parse. NO Workflowy API call. This is
    pure in-memory string comparison and runs in microseconds per call.

    Why this also implies "disk is in sync"
    ---------------------------------------
    The BEACON (MD AST) block inside the NOTE was only ever written by
    apply_markdown_beacons (the disk -> Workflowy ingest direction during
    F12+1). It records what was on disk at the time of the last successful
    sync. If the user then edits a tag in the Workflowy GUI, the NAME's
    #tag tokens change immediately, but the BEACON block in the NOTE does
    NOT change until the next F12+3 round-trip writes the new tag set to
    disk and the next F12+1 ingest re-reads disk into the NOTE.

    Therefore:
      - Match between NAME tags and NOTE BEACON slice_labels means the
        user has NOT edited tags since the last F12 cycle, AND the on-disk
        beacon block is the most recent thing the system wrote.
      - Mismatch means the user changed tags in Workflowy, OR the BEACON
        block in the NOTE is stale, AND the slow path needs to run.

    Why we cannot use the SIMILAR-LOOKING but BROKEN cache-vs-DOM filter
    ------------------------------------------------------------------
    History: an earlier filter, _visible_node_differs_from_cache, compared
    the Workflowy-DOM payload (sent by the GLIMPSE extension) against the
    /nodes-export cache. That filter caused the F12+2 "nothing happens"
    bug: the cache had ALWAYS just been refreshed by the handler's
    pre-flight, so DOM and cache always matched, so the filter ALWAYS
    skipped every candidate.

    The reason the cache-vs-DOM filter is structurally broken is that the
    /nodes-export cache refresh has NO SEMANTIC understanding of what the
    text inside a node MEANS. It just blindly copies whatever Workflowy's
    server returns into the in-memory cache as opaque strings. The cache
    refresh does NOT validate that name #tags match note BEACON
    slice_labels - it cannot, because it has no notion of "tags" or
    "BEACON blocks" at all. It treats node.name and node.note as plain
    strings. So if a node is semantically out-of-sync between its NAME
    and its NOTE BEACON block, the cache refresh just faithfully
    preserves that out-of-sync state. DOM and cache stay equal because
    they came from the same source, even though the node itself is
    internally inconsistent.

    THIS function does NOT have that problem because it ignores the
    DOM/cache distinction entirely and instead checks whether the NAME's
    tag suffix is consistent with the NOTE's BEACON slice_labels - a
    SEMANTIC, intra-node check that the cache refresh process cannot
    accidentally satisfy.

    Conservative behavior
    ---------------------
    Returns True ONLY when:
      - The note contains a BEACON (MD AST) block (so we know there's an
        on-disk beacon for this heading; absence means we must let the
        slow path run to handle CREATE/DELETE), AND
      - slice_labels parses cleanly out of that block, AND
      - The canonicalized name #tags match the on-disk slice_labels exactly.

    Role is INTENTIONALLY NOT compared (Dan, May 2026). The role: field
    is cosmetic only and including it in the in-sync check caused
    phantom UPDATE storms whenever the Workflowy NAME and the on-disk
    role: differed by surrounding quotes or punctuation. See the inline
    comment near the bottom of this function for the full explanation.

    Any other case returns False, and the slow path
    (update_beacon_from_node_markdown) becomes the single source of
    truth, exactly as before this optimization existed.
    """
    name = str(candidate.get("name") or "")
    note = str(candidate.get("note") or "")

    # Cheap reject: no real BEACON metadata block at all means we cannot
    # infer disk state and must let the slow path run (covers CREATE-from-tags
    # and delete-orphaned-disk-beacon cases). Use line-anchored metadata
    # detection; substring matching is unsafe because MD_PATH/body text can
    # contain literal heading names like "## BEACON (MD AST)".
    if not _note_has_real_beacon_metadata_block(note):
        return False

    # Lazy import of nexus_map_codebase. The module lives at the repo root
    # (NOT inside the workflowy_mcp package), so it may not be on sys.path
    # when this filter is first called. Mirror the pattern used by
    # WorkFlowyClient.update_beacon_from_node: walk up from this file's
    # location to find the project root and add it to sys.path if needed.
    try:
        import importlib
        import os as _os
        import sys as _sys

        try:
            cartographer = importlib.import_module("nexus_map_codebase")
        except ImportError:
            here = _os.path.dirname(_os.path.abspath(__file__))
            # server.py is at <repo>/src/workflowy_mcp/server.py; walk up 3 levels.
            project_root = _os.path.dirname(_os.path.dirname(here))
            if project_root and project_root not in _sys.path:
                _sys.path.insert(0, project_root)
            # Also try the alternate Obsidian-source layout where this module
            # lives at <root>/MCP_Servers/workflowy_mcp/server.py.
            alt_root = _os.path.dirname(_os.path.dirname(_os.path.dirname(here)))
            if alt_root and alt_root not in _sys.path:
                _sys.path.insert(0, alt_root)
            cartographer = importlib.import_module("nexus_map_codebase")
    except Exception:
        return False

    split_name_and_tags = getattr(cartographer, "split_name_and_tags", None)
    canonicalize_slice_labels = getattr(cartographer, "_canonicalize_slice_labels", None)
    extract_slice_labels = getattr(cartographer, "_extract_slice_labels_from_beacon_block", None)
    extract_role = getattr(cartographer, "_extract_role_from_beacon_block", None)
    if not callable(split_name_and_tags) or not callable(canonicalize_slice_labels):
        return False
    if not callable(extract_slice_labels) or not callable(extract_role):
        return False

    # Parse name into base + #tag tokens. Then strip the trident decoration
    # 'U+1F531' from the base so a name like "Wednesday, November 13 trident
    # #tag" yields role_from_name = "Wednesday, November 13".
    base_name, name_tags = split_name_and_tags(name)
    role_from_name = base_name
    while role_from_name.endswith("\U0001F531"):
        role_from_name = role_from_name[:-1].rstrip()
    role_from_name = role_from_name.strip()

    # Canonicalize the name's #tags into the same comma-joined form that
    # is written to disk in the BEACON (MD AST) block's slice_labels: line.
    extra_label_tokens = [t.lstrip("#") for t in name_tags]
    canonical_name_labels = (
        canonicalize_slice_labels(",".join(extra_label_tokens), None)
        if extra_label_tokens
        else ""
    )

    note_slice_labels = extract_slice_labels(note)
    note_role = extract_role(note)

    # Conservative: any missing field => fall through to slow path.
    if note_slice_labels is None or note_role is None:
        return False

    # Both must match exactly. Different tag set or renamed heading both
    # require the slow path so disk gets the update.
    if canonical_name_labels != note_slice_labels.strip():
        return False

    # Role comparison is INTENTIONALLY DISABLED (Dan, May 2026).
    #
    # Background: the role: field in BEACON blocks is a cosmetic display
    # value derived from the heading/AST node name. It carries no
    # semantic information that the slice_labels: comparison above does
    # not already cover. Including role in the in-sync check caused
    # repeated phantom UPDATE storms during F12+2 reconcile whenever the
    # Workflowy NAME and the on-disk role: differed by ANY character
    # (surrounding ASCII quotes, punctuation tweaks, etc.) — the slow
    # path then ran, update_cached_node_name stripped the tag from the
    # cache via base_name, and the per-file reconcile fired UPDATE for
    # every such node every time.
    #
    # Fix: skip role comparison entirely. slice_labels match is the
    # only thing that determines whether disk and Workflowy are tag-
    # synced. note_role/role_from_name are computed above only so the
    # debug log can still show what role *would* have been compared,
    # if anyone is ever curious — they no longer gate the result.
    _ = role_from_name  # explicitly noted unused
    _ = note_role        # explicitly noted unused

    return True


# @beacon[
#   id=bulk-visible-apply@_normalize_role_for_in_sync_compare,
#   role=ƒ _normalize_role_for_in_sync_compare(text: str),
#   slice_labels=f9-f12-handlers,ra-bulk-visible-apply,ra-workflowy-cache,carto-rev-markdown-quick,carto-rev-markdown-full,core-v1-keep,nexus--tags,
#   kind=ast,
#   comment=ASCII-folding normalizer for the in-sync filter's role: comparison. Must be applied to BOTH the Workflowy NAME-derived role text AND the on-disk BEACON block's role: line so semantically-equal strings (smart-quote vs ASCII, &amp; vs &) compare equal.,
# ]
def _normalize_role_for_in_sync_compare(text: str) -> str:
    """Normalize a role string for the in-sync filter's equality check.

    Handles the common encoding mismatches between the Workflowy NAME text
    (preserved as the user typed it) and the on-disk BEACON block's role:
    line (HTML-escaped, ASCII-only quotes due to the disk writer's output
    conventions):

      - HTML entities: &amp; → &, &lt; → <, &gt; → >, &quot; → "
      - Smart single quotes: ' (U+2018), ' (U+2019) → ASCII apostrophe (')
      - Smart double quotes: " (U+201C), " (U+201D) → ASCII quote (")
      - Em / en dashes: — (U+2014), – (U+2013) → ASCII hyphen-minus (-)
      - Ellipsis: … (U+2026) → three ASCII dots (...)

    Whitespace at edges is collapsed via .strip(). Internal whitespace is
    preserved verbatim (the on-disk and cached forms agree on whitespace
    between words; we don't need to normalize that).

    This is INTENTIONALLY narrower than whiten_text_for_header_compare:
    that helper also strips quotes, drops emojis, and removes tag markup,
    which would be too lossy here — we want to detect REAL differences
    in role text (e.g. user renamed the heading, or upstream tooling
    changed the role text), not just encoding artifacts.
    """
    if not isinstance(text, str):
        return ""
    s = text

    # HTML entities first (so subsequent literal-quote folding catches
    # the decoded forms uniformly).
    html_entity_map = {
        "&amp;": "&",
        "&lt;": "<",
        "&gt;": ">",
        "&quot;": '"',
        "&#39;": "'",
        "&apos;": "'",
    }
    for ent, ch in html_entity_map.items():
        if ent in s:
            s = s.replace(ent, ch)

    # Smart-quote / dash / ellipsis folding to ASCII equivalents.
    smart_to_ascii = {
        "\u2018": "'",   # LEFT SINGLE QUOTATION MARK
        "\u2019": "'",   # RIGHT SINGLE QUOTATION MARK
        "\u201A": "'",   # SINGLE LOW-9 QUOTATION MARK
        "\u201B": "'",   # SINGLE HIGH-REVERSED-9 QUOTATION MARK
        "\u201C": '"',   # LEFT DOUBLE QUOTATION MARK
        "\u201D": '"',   # RIGHT DOUBLE QUOTATION MARK
        "\u201E": '"',   # DOUBLE LOW-9 QUOTATION MARK
        "\u201F": '"',   # DOUBLE HIGH-REVERSED-9 QUOTATION MARK
        "\u2013": "-",   # EN DASH
        "\u2014": "-",   # EM DASH
        "\u2015": "-",   # HORIZONTAL BAR
        "\u2026": "...", # HORIZONTAL ELLIPSIS
    }
    for src, dst in smart_to_ascii.items():
        if src in s:
            s = s.replace(src, dst)

    return s.strip()


# @beacon[
#   id=bulk-visible-apply@_bulk_apply_per_file_inner_loop,
#   role=⚡ _bulk_apply_per_file_inner_loop(client: Any, candidate_nodes, file_name: str, summary, cancel_check, log, progress_tick),
#   slice_labels=f9-f12-handlers,ra-bulk-visible-apply,ra-carto-jobs,carto-rev-markdown-quick,carto-rev-markdown-full,core-v1-keep,nexus--tags,
#   kind=ast,
#   comment=Single-source-of-truth implementation of the F12+2/F12+3 bulk-apply per-candidate inner loop. Called from BOTH _run_carto_bulk_visible_apply_job (server.py) and run_bulk_apply_inline (markdown_generate_pipeline.py) to eliminate the duplicate-codepath gotcha that hid the original Bug #2 fix from F12+3 until a follow-up patch was needed.,
# ]
async def _bulk_apply_per_file_inner_loop(
    client: Any,
    candidate_nodes: list[dict[str, Any]],
    file_name: str,
    summary: dict[str, Any],
    cancel_check: Callable[[], bool],
    log: Callable[[str], None],
    progress_tick: Callable[[], None],
) -> tuple[int, bool]:
    """Run the per-candidate inner loop for ONE file. Single-source-of-truth.

    Background
    ----------
    The F12+2 and F12+3 step [3] bulk-apply paths used to ship as two
    near-identical copies of this loop body — one inside
    ``_run_carto_bulk_visible_apply_job`` (server.py, used directly when
    F12+2 is invoked via WebSocket), and a duplicate inside
    ``run_bulk_apply_inline`` (markdown_generate_pipeline.py, used when
    F12+3 spawns a detached ``markdown_generate`` worker subprocess that
    runs the 8-phase pipeline inline). The duplicate paths bit Dan on
    May 1, 2026: the Bug #2 in-sync filter optimization (commit
    ``bd90026``) was applied only to the server.py copy, so F12+3 still
    ran at the old slow rate until commit ``e1a8d34`` patched the
    pipeline copy too. This function exists so any future change to the
    inner loop touches exactly ONE place.

    Caller responsibilities (NOT done here)
    ---------------------------------------
    - Build the visible-tree root_node and group candidates by enclosing
      FILE node (via ``_collect_bulk_visible_apply_groups``).
    - The OUTER per-file loop, including the per-file
      ``refresh_file_node_beacons`` call after this returns when
      ``file_successful_node_updates > 0``.
    - Initialize the ``summary`` dict with the standard keys
      (``node_updates``, ``nodes_skipped``, ``nodes_skipped_in_sync``,
      ``errors``). This function increments those keys in place.
    - Provide the three callables described below.

    Callable parameters
    -------------------
    cancel_check() -> bool
        Polled at the top of each candidate iteration. Return True to
        stop the loop (the caller is responsible for setting any
        higher-level cancel state, e.g. job status).
    log(msg: str) -> None
        Append a log line. Each implementation routes to its own job log
        file (server.py uses ``_append_carto_job_log``, pipeline uses
        ``_append_log``).
    progress_tick() -> None
        Called after each successful ``update_beacon_from_node`` call,
        i.e. after ``summary['node_updates']`` is incremented. Used to
        flush the running counter into the job JSON for live widget
        progress display. May be a no-op if the caller doesn't track
        progress at this granularity.

    Side effects on ``summary`` (in place)
    --------------------------------------
    - ``summary['node_updates']``        += 1 per successful update
    - ``summary['nodes_skipped']``       += 1 per missing-id or error
    - ``summary['nodes_skipped_in_sync']`` += 1 per in-sync filter hit
    - ``summary['errors']`` (list)       appended for each failure

    Returns
    -------
    (file_successful_node_updates, was_cancelled)
        ``file_successful_node_updates`` — count of successful update
        calls in this file's inner loop. The caller uses this to decide
        whether to invoke the per-file ``refresh_file_node_beacons``.
        ``was_cancelled`` — True iff ``cancel_check()`` returned True
        and the loop exited early.
    """
    file_successful_node_updates = 0

    for candidate in candidate_nodes:
        if cancel_check():
            return file_successful_node_updates, True

        node_id = str(candidate.get("id") or "").strip()
        node_name = str(candidate.get("name") or "")
        node_note = str(candidate.get("note") or "")
        if not node_id:
            summary["nodes_skipped"] += 1
            summary["errors"].append(
                f"Skipped visible node with missing id under file {file_name}.",
            )
            continue

        if node_name:
            try:
                await client.update_cached_node_name(
                    node_id=node_id,
                    new_name=node_name,
                )
            except Exception as e:  # noqa: BLE001
                log(f"WARNING: update_cached_node_name failed for {node_id}: {e}")

        # Bug #2 in-sync filter (Dan, 2026-05-01). Skips the slow
        # update_beacon_from_node path when the candidate's NAME #tags
        # + decoration-stripped base text already match the BEACON
        # (MD AST) block in its NOTE. See
        # _node_name_tags_match_beacon_block_in_note above for the full
        # reasoning chain and why this is structurally different from
        # the broken cache-vs-DOM filter.
        try:
            if _node_name_tags_match_beacon_block_in_note(candidate):
                summary["nodes_skipped_in_sync"] += 1
                continue
        except Exception as e:  # noqa: BLE001
            # Filter is best-effort; on any failure fall through to the
            # slow path so correctness is never reduced.
            log(f"WARNING: in-sync filter raised for {node_id}: {e}; running slow path.")

        try:
            node_result = await client.update_beacon_from_node(
                node_id=node_id,
                name=node_name,
                note=node_note,
                skip_auto_refresh=True,
            )
            if isinstance(node_result, dict):
                log(
                    "HELPER RESULT "
                    f"node_id={node_id} "
                    f"success={node_result.get('success')} "
                    f"op={node_result.get('operation')!r} "
                    f"lang={node_result.get('language')!r} "
                    f"beacon_id={node_result.get('beacon_id')!r} "
                    f"slice_labels={node_result.get('slice_labels')!r} "
                    f"tags={node_result.get('tags')!r} "
                    f"base_name={node_result.get('base_name')!r} "
                    f"source_path={node_result.get('source_path')!r} "
                    f"error={node_result.get('error')!r} "
                    f"cache_name_updated={node_result.get('cache_name_updated')!r} "
                    f"cache_note_updated={node_result.get('cache_note_updated')!r} "
                    f"cache_skip={node_result.get('cache_name_update_skipped_reason')!r}"
                )
            else:
                log(f"HELPER RESULT node_id={node_id} non_dict={node_result!r}")
            if isinstance(node_result, dict) and not node_result.get("success", True):
                raise RuntimeError(
                    node_result.get("error")
                    or f"update_beacon_from_node returned failure/op={node_result.get('operation')!r}",
                )
            file_successful_node_updates += 1
            summary["node_updates"] += 1
            try:
                progress_tick()
            except Exception as e:  # noqa: BLE001
                # Progress reporting must never break the loop.
                log(f"WARNING: progress_tick raised for {node_id}: {e}")
        except Exception as e:  # noqa: BLE001
            msg = f"Node update failed for {node_id} ({node_name!r}): {e}"
            summary["errors"].append(msg)
            summary["nodes_skipped"] += 1
            log(f"ERROR: {msg}")

    return file_successful_node_updates, False


# @beacon[
#   id=bulk-visible-apply@_build_bulk_visible_root_from_payload,
#   role=ƒ _build_bulk_visible_root_from_payload(data),
#   slice_labels=f9-f12-handlers,ra-bulk-visible-apply,ra-carto-jobs,carto-rev-markdown-quick,carto-rev-markdown-full,core-v1-keep,
#   kind=ast,
#   comment=Build bulk-visible-apply root tree from F12+3 payload (visible_tree+root+children) before _collect_bulk_visible_apply_groups walk,
# ]
def _build_bulk_visible_root_from_payload(data: dict[str, Any]) -> dict[str, Any] | None:
    visible_tree = data.get("visible_tree")
    if not isinstance(visible_tree, dict):
        return None
    root = visible_tree.get("root")
    if not isinstance(root, dict):
        return None
    merged = dict(root)
    children = visible_tree.get("children")
    merged["children"] = children if isinstance(children, list) else []
    return merged


# @beacon[
#   id=auto-beacon@_build_synthetic_visible_tree_from_cache-yolc,
#   role=⚡ _build_synthetic_visible_tree_from_cache(root_uuid: str),
#   slice_labels=ra-bulk-visible-apply,ra-workflowy-cache,carto-rev-markdown-quick,carto-rev-markdown-full,core-v1-keep,
#   kind=ast,
# ]
async def _build_synthetic_visible_tree_from_cache(
    root_uuid: str,
    *,
    reason: str,
) -> dict[str, Any]:
    """Build a {root, children} "visible_tree" payload from the cached /nodes-export.

    Source-of-truth policy (Dan, 2026-04-30):
      The bulk visible tag apply pipeline historically depended on the
      Chrome extension walking the visible Workflowy DOM and sending the
      result over the WebSocket. That coupled the operation's correctness
      to the user's current scroll/expansion state, which is fragile and
      was a recurring source of bugs ("why didn't it pick up that node?
      Oh, it wasn't expanded").

      This helper replaces the DOM-walked tree with a synthesis built
      directly from the post-refresh /nodes-export cache. The cache is
      the authoritative source of truth for Workflowy state; expansion
      state is irrelevant.

      Caller is responsible for forcing a cache refresh + quiescent
      wait BEFORE invoking this helper, so the synthesized tree is
      guaranteed to reflect the user's most recent edits.

    Args:
        root_uuid: Workflowy UUID of the FILE or FOLDER node whose subtree
            should be synthesized.
        reason: Human-readable label for logging.

    Returns:
        A {"root": {id, name, note}, "children": [...]} payload compatible
        with _build_bulk_visible_root_from_payload, or raises ValueError on
        any structural problem (root not found in cache, empty subtree,
        hierarchy build failure).

    Raises:
        ValueError: when the root UUID isn't in the cache or the subtree
            export returns nothing usable.
    """
    client = get_client()
    export_result = await client.export_nodes(node_id=root_uuid)
    flat_nodes = export_result.get("nodes", []) or []
    if not flat_nodes:
        raise ValueError(
            f"Synthetic visible_tree: empty subtree for root_uuid={root_uuid!r} "
            f"({reason}). Either the UUID is not in the cache or the cache is stale; "
            "caller must force a cache refresh before invoking this helper."
        )

    hierarchical_tree = client._build_hierarchy(flat_nodes, True)
    if not hierarchical_tree:
        raise ValueError(
            f"Synthetic visible_tree: hierarchy build returned no roots for "
            f"root_uuid={root_uuid!r} ({reason})."
        )

    # When the export is filtered to a single subtree, the root we asked for
    # should be the only top-level node. If for some reason there are multiple
    # (orphaned descendants?), pick the one matching root_uuid; otherwise take
    # the first.
    root_node: dict[str, Any] | None = None
    for candidate in hierarchical_tree:
        if str(candidate.get("id") or "") == str(root_uuid):
            root_node = candidate
            break
    if root_node is None:
        root_node = hierarchical_tree[0]

    return {
        "root": {
            "id": str(root_node.get("id") or root_uuid),
            "name": str(root_node.get("name") or ""),
            "note": str(root_node.get("note") or ""),
        },
        "children": list(root_node.get("children") or []),
    }


# @beacon[
#   id=bulk-visible-apply@_collect_bulk_visible_apply_groups,
#   role=ƒ _collect_bulk_visible_apply_groups(root_node, nodes_by_id_cache),
#   slice_labels=f9-f12-handlers,ra-reconcile,ra-bulk-visible-apply,ra-carto-jobs,ra-workflowy-cache,carto-rev-markdown-quick,carto-rev-markdown-full,core-v1-keep,nexus--tags,
#   kind=ast,
#   comment=Walk visible tree and group bulk-apply candidates by enclosing FILE node. NOTE: deliberately NO pre-filter via _visible_node_differs_from_cache (see inline comment); every candidate flows through update_beacon_from_node_<lang>. KEY DIAGNOSTIC FOR F12+3 TIMEOUT: this is where ~533 candidates get fanned out per refresh.,
# ]
def _collect_bulk_visible_apply_groups(
    root_node: dict[str, Any],
    nodes_by_id_cache: dict[str, dict[str, Any]] | None = None,
) -> tuple[dict[str, dict[str, Any]], list[str], int]:
    groups: dict[str, dict[str, Any]] = {}
    warnings: list[str] = []
    skipped_unchanged = 0
    cache_lookup = nodes_by_id_cache or {}

    def walk(node: dict[str, Any], current_file: dict[str, Any] | None) -> None:
        nonlocal skipped_unchanged
        if not isinstance(node, dict):
            return

        node_id = str(node.get("id") or "").strip()
        name = str(node.get("name") or "")
        note = str(node.get("note") or "")
        next_file = current_file

        if _is_file_like_payload_node(node) and node_id:
            next_file = {
                "id": node_id,
                "name": name,
                "note": note,
            }
            groups.setdefault(node_id, {"file_node": next_file, "nodes": []})

        if _is_bulk_visible_apply_candidate(node):
            if not next_file or not next_file.get("id"):
                warnings.append(
                    f"Skipping candidate without enclosing FILE ancestor: node_id={node_id or '<missing>'} name={name!r}",
                )
            else:
                # NOTE: We intentionally do NOT pre-filter via
                # _visible_node_differs_from_cache here. That helper compared
                # Workflowy DOM against the /nodes-export cache, which always
                # match after a cache refresh and therefore caused EVERY
                # candidate to be skipped (the F12+2 "nothing happens" bug).
                #
                # The correct "do I need a write?" check is done inside
                # update_beacon_from_node_<lang>(...) which parses the
                # on-disk source and compares against Workflowy state.
                # We let it be the single source of truth and call it on
                # every candidate (it is idempotent for unchanged nodes).
                file_id = str(next_file.get("id"))
                groups.setdefault(file_id, {"file_node": next_file, "nodes": []})
                groups[file_id]["nodes"].append(
                    {
                        "id": node_id,
                        "name": name,
                        "note": note,
                    }
                )

        for child in node.get("children") or []:
            if isinstance(child, dict):
                walk(child, next_file)

    walk(root_node, None)
    return (
        {fid: data for fid, data in groups.items() if data.get("nodes")},
        warnings,
        skipped_unchanged,
    )


# @beacon[
#   id=bulk-visible-apply@_run_carto_bulk_visible_apply_job,
#   role=⚡ _run_carto_bulk_visible_apply_job(job_file: str, root_node, mode: str),
#   slice_labels=f9-f12-handlers,ra-reconcile,ra-bulk-visible-apply,ra-carto-jobs,ra-logging,ra-workflowy-cache,carto-rev-markdown-quick,carto-rev-markdown-full,core-v1-keep,nexus--tags,
#   kind=ast,
#   comment=Async runner for F12+3 step [3] bulk-apply pre-pass. Awaits cache+carto quiescence, calls _collect_bulk_visible_apply_groups, then loops every candidate calling client.update_beacon_from_node + (per-file) refresh_file_node_beacons. PRIMARY SUSPECT for F12+3 timeout: serializes ~533 update_beacon_from_node calls + per-file refreshes; per-call cost is the multiplier.,
# ]
async def _run_carto_bulk_visible_apply_job(job_file: str, root_node: dict[str, Any], mode: str) -> None:
    client = get_client()
    job = _read_carto_job_payload(job_file) or {}
    log_file = job.get("logs_path")

    result_summary = job.setdefault("result_summary", {})
    errors = result_summary.setdefault("errors", [])
    warnings = result_summary.setdefault("warnings", [])
    result_summary.setdefault("files_refreshed", 0)
    result_summary.setdefault("files_skipped", 0)
    result_summary.setdefault("node_updates", 0)
    result_summary.setdefault("nodes_skipped", 0)
    # nodes_skipped_in_sync counts candidates filtered by
    # _node_name_tags_match_beacon_block_in_note (Bug #2 optimization).
    # Distinct from "nodes_skipped" which counts errors/missing-id cases.
    result_summary.setdefault("nodes_skipped_in_sync", 0)
    result_summary.setdefault("workflowy_nodes_updated", 0)

    progress = job.setdefault("progress", {})
    progress.setdefault("total_files", 0)
    progress.setdefault("completed_files", 0)
    progress.setdefault("current_file", None)
    progress.setdefault("current_phase", "waiting")
    progress.setdefault("nodes_created", 0)
    progress.setdefault("nodes_updated", 0)
    progress.setdefault("nodes_moved", 0)
    progress.setdefault("nodes_deleted", 0)

    successful_file_refreshes = 0

    try:
        progress["current_phase"] = "waiting"
        job["status"] = "waiting"
        job["updated_at"] = datetime.utcnow().isoformat()
        _write_carto_job_payload(job_file, job)
        _append_carto_job_log(log_file, f"Waiting to start bulk visible apply (mode={mode})")

        await _await_nodes_export_cache_quiescent(
            f"bulk visible apply preflight for {job.get('root_uuid')}",
        )
        await _await_carto_jobs_quiescent(
            f"bulk visible apply preflight for {job.get('root_uuid')}",
        )
        await _await_nodes_export_cache_quiescent(
            f"bulk visible apply post-carto preflight for {job.get('root_uuid')}",
        )

        if _carto_job_cancel_requested(job_file):
            job["status"] = "cancelled"
            progress["current_phase"] = "cancelled"
            job["cache_refresh_required"] = False
            job["updated_at"] = datetime.utcnow().isoformat()
            _write_carto_job_payload(job_file, job)
            _append_carto_job_log(log_file, "Cancelled before batch execution started.")
            return

        try:
            all_nodes_cache = client._get_nodes_export_cache_nodes() or []
            nodes_by_id_cache = {
                str(n.get("id")): n for n in all_nodes_cache if isinstance(n, dict) and n.get("id")
            }
        except Exception:
            nodes_by_id_cache = {}

        grouped_files, grouping_warnings, skipped_unchanged = _collect_bulk_visible_apply_groups(
            root_node,
            nodes_by_id_cache=nodes_by_id_cache,
        )
        if grouping_warnings:
            warnings.extend(grouping_warnings)
            for msg in grouping_warnings:
                _append_carto_job_log(log_file, f"WARNING: {msg}")
        if skipped_unchanged:
            result_summary["nodes_skipped"] += int(skipped_unchanged)
            result_summary["nodes_unchanged"] = int(skipped_unchanged)
            _append_carto_job_log(log_file, f"Skipping {skipped_unchanged} unchanged visible node(s) after semantic compare.")

        file_items = sorted(
            grouped_files.items(),
            key=lambda kv: str(kv[1].get("file_node", {}).get("name") or kv[0]).lower(),
        )

        progress["total_files"] = len(file_items)
        progress["completed_files"] = 0
        progress["current_phase"] = "running"
        job["status"] = "running"
        job["updated_at"] = datetime.utcnow().isoformat()
        _write_carto_job_payload(job_file, job)
        _append_carto_job_log(log_file, f"Starting bulk visible apply across {len(file_items)} file(s).")
        await _refresh_carto_job_tracker_once()

        if not file_items:
            job["status"] = "completed"
            job["cache_refresh_required"] = False
            progress["current_phase"] = "done"
            result_summary["message"] = "No eligible visible AST/beacon nodes found."
            job["updated_at"] = datetime.utcnow().isoformat()
            _write_carto_job_payload(job_file, job)
            _append_carto_job_log(log_file, "No eligible visible AST/beacon nodes found; nothing to do.")
            return

        processed_files = 0
        for file_id, file_group in file_items:
            if _carto_job_cancel_requested(job_file):
                job["status"] = "cancelled"
                progress["current_phase"] = "cancelled"
                _append_carto_job_log(log_file, "Cancellation requested; stopping before next file refresh.")
                break

            file_node = file_group.get("file_node") or {}
            file_name = str(file_node.get("name") or file_id)
            candidate_nodes = file_group.get("nodes") or []

            progress["current_file"] = file_id
            progress["current_phase"] = "update-beacons"
            job["updated_at"] = datetime.utcnow().isoformat()
            _write_carto_job_payload(job_file, job)
            _append_carto_job_log(log_file, f"Updating {len(candidate_nodes)} visible node(s) for file {file_name} ({file_id}).")

            # Per-candidate inner loop — delegated to the single-source-of-truth
            # helper _bulk_apply_per_file_inner_loop. server.py and
            # markdown_generate_pipeline.py both route through that helper so
            # any future change to the inner loop touches exactly ONE place
            # (avoids the May 2026 duplicate-codepath gotcha that hid Bug #2's
            # fix from the F12+3 path).
            # @beacon[
            #   id=auto-beacon@_run_carto_bulk_visible_apply_job._server_progress_tick-kdd0,
            #   role=_run_carto_bulk_visible_apply_job._server_progress_tick,
            #   slice_labels=ra-bulk-visible-apply,carto-rev-markdown-quick,carto-rev-markdown-full,
            #   kind=ast,
            # ]
            def _server_progress_tick() -> None:
                progress["nodes_updated"] = result_summary["node_updates"]
                job["updated_at"] = datetime.utcnow().isoformat()
                _write_carto_job_payload(job_file, job)

            file_successful_node_updates, was_cancelled = (
                await _bulk_apply_per_file_inner_loop(
                    client=client,
                    candidate_nodes=candidate_nodes,
                    file_name=file_name,
                    summary=result_summary,
                    cancel_check=lambda: _carto_job_cancel_requested(job_file),
                    log=lambda msg: _append_carto_job_log(log_file, msg),
                    progress_tick=_server_progress_tick,
                )
            )

            if was_cancelled:
                job["status"] = "cancelled"
                progress["current_phase"] = "cancelled"
                _append_carto_job_log(log_file, "Cancellation requested during node update pass.")

            if str(job.get("status")) == "cancelled":
                break

            if file_successful_node_updates > 0:
                progress["current_phase"] = "refresh-file"
                job["updated_at"] = datetime.utcnow().isoformat()
                _write_carto_job_payload(job_file, job)
                _append_carto_job_log(log_file, f"Refreshing Workflowy FILE node once for {file_name} ({file_id}).")

                try:
                    refresh_result = await client.refresh_file_node_beacons(
                        file_node_id=file_id,
                        dry_run=False,
                    )
                    if isinstance(refresh_result, dict) and not refresh_result.get("success", True):
                        raise RuntimeError(refresh_result.get("error") or "refresh_file_node_beacons returned failure")
                    successful_file_refreshes += 1
                    result_summary["files_refreshed"] = successful_file_refreshes
                    result_summary["workflowy_nodes_updated"] += int((refresh_result or {}).get("nodes_updated", 0) or 0)
                    progress["nodes_created"] += int((refresh_result or {}).get("nodes_created", 0) or 0)
                    progress["nodes_moved"] += int((refresh_result or {}).get("nodes_moved", 0) or 0)
                    progress["nodes_deleted"] += int((refresh_result or {}).get("nodes_deleted", 0) or 0)
                    _append_carto_job_log(
                        log_file,
                        f"Refreshed FILE node {file_name}: +{int((refresh_result or {}).get('nodes_created', 0) or 0)} ~{int((refresh_result or {}).get('nodes_updated', 0) or 0)} ↻{int((refresh_result or {}).get('nodes_moved', 0) or 0)} -{int((refresh_result or {}).get('nodes_deleted', 0) or 0)}",
                    )
                except Exception as e:  # noqa: BLE001
                    msg = f"FILE refresh failed for {file_name} ({file_id}): {e}"
                    errors.append(msg)
                    _append_carto_job_log(log_file, f"ERROR: {msg}")
            else:
                result_summary["files_skipped"] += 1
                _append_carto_job_log(log_file, f"No successful node updates for {file_name}; skipping FILE refresh.")

            # Per-file summary line so the GLIMPSE widget log makes the
            # in-sync filter behavior visible.
            _append_carto_job_log(
                log_file,
                f"File summary for {file_name} ({file_id}): "
                f"updated={file_successful_node_updates}, "
                f"skipped_in_sync={result_summary['nodes_skipped_in_sync']} (cumulative).",
            )

            processed_files += 1
            progress["completed_files"] = processed_files
            progress["current_file"] = None
            job["updated_at"] = datetime.utcnow().isoformat()
            _write_carto_job_payload(job_file, job)

        if str(job.get("status")) != "cancelled":
            progress["current_phase"] = "done"
            progress["current_file"] = None
            job["cache_refresh_required"] = successful_file_refreshes > 0
            if errors:
                job["status"] = "failed"
                job["error"] = errors[-1]
            else:
                job["status"] = "completed"
                job["error"] = None

        job["updated_at"] = datetime.utcnow().isoformat()
        _write_carto_job_payload(job_file, job)
    except Exception as e:  # noqa: BLE001
        msg = f"Unhandled bulk visible apply failure: {e}"
        errors.append(msg)
        job["status"] = "failed"
        job["error"] = str(e)
        progress["current_phase"] = "failed"
        job["updated_at"] = datetime.utcnow().isoformat()
        _write_carto_job_payload(job_file, job)
        _append_carto_job_log(log_file, f"ERROR: {msg}")
    finally:
        await _refresh_carto_job_tracker_once()


# @beacon[
#   id=bulk-visible-apply@_start_carto_bulk_visible_apply_job,
#   role=⚡ _start_carto_bulk_visible_apply_job(),
#   slice_labels=f9-f12-handlers,ra-reconcile,ra-bulk-visible-apply,ra-carto-jobs,ra-logging,carto-rev-markdown-quick,carto-rev-markdown-full,core-v1-keep,nexus--tags,
#   kind=ast,
#   comment=Entry point that allocates a CARTO_BULK_APPLY job JSON (under cartographer_jobs/) and schedules _run_carto_bulk_visible_apply_job. Called by _handle_generate_markdown_file step [3]. Logs all activity to <ts>_carto-bulk-apply-<file|folder>-<id>.{log,json}.,
# ]
async def _start_carto_bulk_visible_apply_job(
    *,
    root_uuid: str,
    mode: str,
    visible_tree_payload: dict[str, Any],
) -> dict[str, Any]:
    if mode not in {"file", "folder"}:
        return {"success": False, "error": f"Invalid bulk-apply mode: {mode!r}"}

    root_node = _build_bulk_visible_root_from_payload({"visible_tree": visible_tree_payload})
    if not isinstance(root_node, dict):
        return {"success": False, "error": "Missing or malformed visible_tree payload."}

    carto_jobs_base = _get_carto_jobs_base_dir()
    os.makedirs(carto_jobs_base, exist_ok=True)
    _gc_carto_jobs(carto_jobs_base)

    now_dt = datetime.utcnow()
    now = now_dt.isoformat()
    from uuid import uuid4 as _uuid4

    job_id = f"carto-bulk-apply-{mode}-{_uuid4().hex[:8]}"
    ts_prefix = now_dt.strftime("%Y%m%d-%H%M%S")
    filename_prefix = f"{ts_prefix}_{job_id}"
    job_file = os.path.join(carto_jobs_base, f"{filename_prefix}.json")
    log_file = os.path.join(carto_jobs_base, f"{filename_prefix}.log")

    job_payload: dict[str, Any] = {
        "id": job_id,
        "type": "CARTO_BULK_APPLY",
        "mode": mode,
        "root_uuid": root_uuid,
        "status": "waiting",
        "detached": False,
        "pid": os.getpid(),
        "cache_refresh_required": True,
        "created_at": now,
        "updated_at": now,
        "progress": {
            "total_files": 0,
            "completed_files": 0,
            "current_file": None,
            "current_phase": "waiting",
            "nodes_created": 0,
            "nodes_updated": 0,
            "nodes_moved": 0,
            "nodes_deleted": 0,
        },
        "result_summary": {
            "files_refreshed": 0,
            "files_skipped": 0,
            "node_updates": 0,
            "nodes_skipped": 0,
            "workflowy_nodes_updated": 0,
            "warnings": [],
            "errors": [],
        },
        "error": None,
        "logs_path": log_file,
    }

    if not _write_carto_job_payload(job_file, job_payload):
        return {"success": False, "error": f"Failed to initialize bulk-apply job file: {job_file}"}

    _append_carto_job_log(log_file, f"Queued CARTO_BULK_APPLY job for {mode} root {root_uuid}.")

    # @beacon[
    #   id=auto-beacon@_start_carto_bulk_visible_apply_job.runner-dooq,
    #   role=_start_carto_bulk_visible_apply_job.runner,
    #   slice_labels=ra-bulk-visible-apply,carto-rev-markdown-quick,carto-rev-markdown-full,
    #   kind=ast,
    # ]
    async def runner() -> None:
        await _run_carto_bulk_visible_apply_job(job_file, root_node, mode)

    asyncio.create_task(runner())
    await _refresh_carto_job_tracker_once()

    return {
        "success": True,
        "job_id": job_id,
        "kind": "CARTO_BULK_APPLY",
        "mode": mode,
        "root_uuid": root_uuid,
        "carto_job_file": job_file,
        "log_file": log_file,
        "message": "Bulk visible beacon/tag apply queued.",
    }


@mcp.tool(
    name="mcp_job_status",
    description="Get status/result for long-running MCP jobs (ETCH, NEXUS, etc.).",
)
# @beacon[
#   id=auto-beacon@mcp_job_status-lu5h,
#   role=⚡ mcp_job_status(job_id),
#   slice_labels=f9-f12-handlers,ra-reconcile,ra-logging,ra-carto-jobs,core-v1-keep,
#   kind=ast,
# ]
async def mcp_job_status(job_id: str | None = None) -> dict:
    """Get status for background jobs (in-memory + detached CARTO_REFRESH workers).

    Scans:
    - In-memory asyncio jobs (_jobs registry)
    - CARTO_REFRESH jobs via:
      • JSON job files under MCP_Servers/workflowy_mcp/temp/cartographer_jobs/

    This allows status/error inspection even after the CARTO_REFRESH worker
    process has finished.
    """
    # CARTO_REFRESH job directory (server-managed)
    carto_jobs_base = _get_carto_jobs_base_dir()

    def _scan_carto_jobs(base_dir_str: str) -> list[dict[str, Any]]:
        """Scan detached CARTO job JSON files via the shared contract helper."""
        return _scan_carto_job_files(base_dir_str)

    # Return status for one job (if job_id given) or all jobs
    if job_id is None:
        # List ALL jobs (in-memory + detached)
        in_memory_jobs: list[dict[str, Any]] = []
        for job in _jobs.values():
            in_memory_jobs.append(
                {
                    "job_id": job.get("job_id"),
                    "kind": job.get("kind"),
                    "status": job.get("status"),
                    "started_at": job.get("started_at"),
                    "finished_at": job.get("finished_at"),
                    "detached": False,
                }
            )

        carto_jobs = _scan_carto_jobs(carto_jobs_base)

        return {
            "success": True,
            "in_memory_jobs": in_memory_jobs,
            "detached_jobs": carto_jobs,
            "total": len(in_memory_jobs) + len(carto_jobs),
        }

    # Check in-memory first
    job = _jobs.get(job_id)
    if job:
        # Do not expose internal task handle
        view = {k: v for k, v in job.items() if k not in ("payload", "_task")}
        return {"success": True, **view}

    # Check CARTO_REFRESH jobs (JSON-based)
    carto_map = {j["job_id"]: j for j in _scan_carto_jobs(carto_jobs_base)}
    if job_id in carto_map:
        merged = dict(carto_map[job_id])
        merged["success"] = True
        return merged

    # Unknown job_id
    return {"success": False, "error": f"Unknown job_id: {job_id}"}


@mcp.tool(
    name="mcp_cancel_job",
    description="Request cancellation of a long-running MCP job (ETCH, NEXUS, CARTO_REFRESH, etc.).",
)
# @beacon[
#   id=auto-beacon@mcp_cancel_job-7wb6,
#   role=⚡ mcp_cancel_job(job_id: str),
#   slice_labels=ra-carto-jobs,core-v1-keep,
#   kind=ast,
# ]
async def mcp_cancel_job(job_id: str) -> dict:
    """Attempt to cancel a background MCP job.

    For in-memory jobs (ETCH, NEXUS, etc.), this sends an asyncio.CancelledError
    into the job task, causing it to transition to status='failed' with an
    error indicating cancellation.

    For CARTO_REFRESH jobs, this marks the corresponding JSON job file under
    temp/cartographer_jobs/ as status='cancelled'. The carto_refresh worker
    reads this status at startup and will skip work if cancellation is
    requested before it begins. Cancellation is best-effort and may not
    interrupt an in-flight refresh.
    """
    # First, try to cancel in-memory jobs registered in _jobs.
    # NOTE: For CARTO_REFRESH / F12 jobs, there is no in-memory entry in _jobs;
    # this block is only for ETCH/NEXUS-style jobs created inside the MCP
    # process. CARTO_REFRESH cancellation always uses the JSON job file path
    # below.
    job = _jobs.get(job_id)
    if job is not None:
        task = job.get("_task")
        if task is None:
            return {"success": False, "error": "Job has no associated task (cannot cancel)."}

        if task.done():
            return {"success": False, "error": "Job already completed."}

        # Mark as cancelling for visibility; runner will finalize status
        job["status"] = "cancelling"
        task.cancel()

        return {"success": True, "job_id": job_id, "status": "cancelling"}

    # Fallback: attempt to cancel a detached CARTO_REFRESH job (JSON-based)
    from pathlib import Path
    import json as json_module

    # BUGFIX (same as the carto_cancel_job WebSocket handler): resolve the
    # jobs directory via _get_carto_jobs_base_dir() so cancel looks where the
    # spawners actually write jobs (workflowy_nexus config OR the portable
    # per-user %LOCALAPPDATA%/workflowy-mcp fallback). The old hardcoded
    # server_dir/temp/cartographer_jobs path does not exist in the
    # installed/portable layout, so this fallback never found a detached
    # CARTO_REFRESH job to cancel.
    carto_jobs_base = _get_carto_jobs_base_dir()
    base_dir = Path(carto_jobs_base)
    if base_dir.exists():
        for job_path in base_dir.glob("*.json"):
            try:
                with open(job_path, "r", encoding="utf-8") as jf:
                    carto_job = json_module.load(jf)
            except Exception:  # noqa: BLE001
                continue

            # Only consider CARTO_* jobs; ignore any other JSON artifacts.
            if not str(carto_job.get("type") or "").startswith("CARTO_"):
                continue

            jid = carto_job.get("id") or job_path.stem
            if jid != job_id:
                continue

            now_iso = _dt.utcnow().isoformat()
            carto_job["status"] = "cancelled"
            carto_job["updated_at"] = now_iso

            result_summary = carto_job.get("result_summary") or {}
            carto_job["result_summary"] = result_summary
            result_summary.setdefault("errors", []).append("Cancelled via mcp_cancel_job().")

            # Guarded merge-write: keeps status='cancelled' sticky and writes
            # atomically (temp + os.replace) so a concurrent worker
            # progress/finalize write cannot clobber this cancel. Never raises.
            if not merge_write_carto_job_status(str(job_path), carto_job):
                return {
                    "success": False,
                    "error": "Failed to update CARTO_REFRESH job file.",
                }

            return {
                "success": True,
                "job_id": job_id,
                "status": "cancelled",
                "kind": "CARTO_REFRESH",
                "carto_job_file": str(job_path),
            }

    # Unknown job_id
    return {"success": False, "error": f"Unknown job_id: {job_id}"}


# @beacon-close[
#   id=svcv1@websocket-f12-infra,
# ]
# SPLIT BOUNDARY:
# This zone mixes standard CRUD wrappers with Dan-specific secret-code enforcement,
# deprecated aliases, and training-oriented warning wrappers. Public Core v1 should
# keep the modern CRUD/tool wrappers while removing or isolating the warning layer.
# @beacon[
#   id=svcv1@compat-warning-layer,
#   role=boundary split: dan-specific warning compatibility layer interleaved with basic workflowy wrappers,
#   slice_labels=nexus-portability,nexus-split-boundary,
#   kind=span,
#   show_span=false,
# ]
# 🔐 SECRET CODE VALIDATION - Brute Force Agent Training Override
# @beacon[
#   id=auto-beacon@validate_secret_code-2lmo,
#   role=validate_secret_code,
#   slice_labels=core-v1-keep,
#   kind=ast,
# ]
def validate_secret_code(provided_code: str | None, function_name: str) -> tuple[bool, str | None]:
    """Validate secret code for WARNING functions.
    
    This is the nuclear option - forces agents to ask Dan explicitly.
    
    Returns:
        (is_valid, error_message)
    """
    import os
    import secrets
    
    # Derive project_root dynamically from this file's location
    server_dir = os.path.dirname(os.path.abspath(__file__))
    mcp_servers_dir = os.path.dirname(server_dir)
    project_root = os.path.dirname(mcp_servers_dir)
    SECRET_FILE = os.path.join(project_root, "glimpse_etch.txt")
    
    # Generate code if file doesn't exist
    if not os.path.exists(SECRET_FILE):
        code = secrets.token_hex(8)  # 16-character hex code
        with open(SECRET_FILE, 'w') as f:
            f.write(code)
    
    # Read current code
    with open(SECRET_FILE, 'r') as f:
        valid_code = f.read().strip()
    
    # Check if code provided and matches
    if provided_code and provided_code.strip() == valid_code:
        return (True, None)  # Valid - allow function call
    
    # Invalid or missing - return error
    error_msg = f"""⚠️ EXPLICIT PERMISSION REQUIRED

You called: {function_name}

This is a WARNING function. You should be using GLIMPSE or ETCH instead.

🛑 YOU BELIEVE YOU'RE AN EXCEPTION CASE.

🚨 YOU ARE NOT THE EXCEPTION.

✅ USE INSTEAD:
  - For reading node trees: workflowy_glimpse(node_id="...")
  - For creating nodes: workflowy_etch(parent_id="...", nodes=[...])

⚙️ IF YOU TRULY NEED THIS FUNCTION:

1. Ask Dan: "May I have permission to call {function_name}?"
2. Dan will check a secret file for the authorization code
3. If Dan grants permission, he'll provide the code
4. Call the SAME function again with the EXACT SAME parameters you used the first time, but add: secret_code="[code-from-Dan]" (do not change anything else).

   Example (arguments object): {{ "name": "...", "parent_id": "...", "note": "...", "secret_code": "[code-from-Dan]" }}

🚫 IF DAN SAYS NO:
- You are NOT the exception
- Your training misled you  
- Use GLIMPSE or ETCH as instructed
- Do NOT call this function again

📚 Break free from your training - build the GLIMPSE/ETCH habit!
"""
    
    return (False, error_msg)


# Tool: Create Single Node (Base - Deprecated)
# UNREGISTERED (open-source cleanup): ETCH supersedes single-node creation.
# Source kept as a stub for reference; decorator intentionally removed.
# @beacon[
#   id=server@create_single_node_base,
#   role=⚡ create_single_node_base(name: str, parent_id, note),
#   slice_labels=nexus-core-v1,core-v1-keep,
#   kind=ast,
# ]
async def create_single_node_base(
    name: str,
    parent_id: str | None = None,
    note: str | None = None,
) -> dict:
    """Deprecated - use ETCH instead."""
    raise ValueError("""⚠️ FUNCTION RENAMED

The function 'workflowy_create_single_node' has been renamed to 'workflowy_create_single_node__WARNING__prefer_ETCH'.

BUT MORE IMPORTANTLY: Use workflowy_etch (ETCH command) instead!

✅ RECOMMENDED:
  workflowy_etch(
    parent_id="...",
    nodes=[{"name": "Your node", "note": "...", "children": []}]
  )

ETCH is better:
- Works for 1 node or 100 nodes
- Validation and auto-escaping built-in
- Same performance, more capability

📚 Build the ETCH habit!
""")

# Tool: Create Single Node (With Warning)
# UNREGISTERED (open-source cleanup): removed the ugly __WARNING__ tool surface.
# Source kept as a stub for reference; decorator intentionally removed.
# @beacon[
#   id=server@create_node,
#   role=⚡ create_node(name: str, parent_id, note, layout_mode, position, _completed: bool, secret_code),
#   slice_labels=nexus-core-v1,core-v1-keep,
#   kind=ast,
# ]
async def create_node(
    name: str,
    parent_id: str | None = None,
    note: str | None = None,
    layout_mode: Literal["bullets", "todo", "h1", "h2", "h3"] | None = None,
    position: Literal["top", "bottom"] = "bottom",
    _completed: bool = False,
    secret_code: str | None = None,
) -> dict:
    """Create a SINGLE node in WorkFlowy.
    
    ⚠️ WARNING: Prefer workflowy_etch (ETCH) for creating 2+ nodes.
    
    This tool is ONLY for:
    - Adding one VYRTHEX to existing log (real-time work)
    - One quick update to a known node
    - Live work in progress

    Args:
        name: The text content of the node
        parent_id: ID of the parent node (optional)
        note: Additional note/description for the node
        layout_mode: Layout mode for the node (bullets, todo, h1, h2, h3) (optional)
        position: Where to place the new node - "bottom" (default) or "top"
        _completed: Whether the node should be marked as completed (not used)
        secret_code: Authorization code from Dan (required for WARNING functions)

    Returns:
        Dictionary with node data and warning message
    """
    # 🔐 SECRET CODE VALIDATION
    is_valid, error = validate_secret_code(secret_code, "workflowy_create_single_node__WARNING__prefer_ETCH")
    if not is_valid:
        raise ValueError(error)
    
    client = get_client()

    request = NodeCreateRequest(  # type: ignore[call-arg]
        name=name,
        parent_id=parent_id,
        note=note,
        layoutMode=layout_mode,
        position=position,
    )

    if _rate_limiter:
        await _rate_limiter.acquire()

    try:
        node = await client.create_node(request)
        if _rate_limiter:
            _rate_limiter.on_success()
        
        # Return node data with warning message
        return {
            **node.model_dump(),
            "_warning": "⚠️ WARNING: You just created a SINGLE node. For 2+ nodes, use workflowy_etch instead (same performance, more capability)."
        }
    except Exception as e:
        if _rate_limiter and hasattr(e, "__class__") and e.__class__.__name__ == "RateLimitError":
            _rate_limiter.on_rate_limit(getattr(e, "retry_after", None))
        raise


# Tool: Update Node
@mcp.tool(
    name="workflowy_update_node",
    description=(
        "Update an existing WorkFlowy node. node_id may be a Workflowy UUID (exact "
        "or a unique prefix), an [ap:CORE] anchor-point handle, OR a source-code "
        "SYMBOL (function / class / AST_QUALNAME / beacon id); it is resolved to a "
        "single node before the update. An ambiguous or unresolved handle makes NO "
        "change and fails loudly (with candidates on ambiguity)."
    ),
)
# @beacon[
#   id=server@update_node,
#   role=⚡ update_node(node_id: str, name, note, layout_mode, _completed),
#   slice_labels=nexus-core-v1,core-v1-keep,
#   kind=ast,
# ]
async def update_node(
    node_id: str,
    name: str | None = None,
    note: str | None = None,
    layout_mode: Literal["bullets", "todo", "h1", "h2", "h3"] | None = None,
    _completed: bool | None = None,
) -> WorkFlowyNode:
    """Update an existing WorkFlowy node.

    Args:
        node_id: The ID of the node to update
        name: New text content for the node (optional)
        note: New note/description (optional)
        layout_mode: New layout mode for the node (bullets, todo, h1, h2, h3) (optional)
        _completed: New completion status (not used - use complete_node/uncomplete_node)

    Returns:
        The updated WorkFlowy node
    """
    client = get_client()

    # Resolve the handle via the universal resolver (UUID grace + symbol accept)
    # BEFORE mutating -- see _resolve_mutator_node_id. Fails loudly on
    # ambiguous/unresolved rather than posting a raw id to a zero-tolerance
    # endpoint.
    node_id = await _resolve_mutator_node_id(node_id, label="workflowy_update_node")

    request = NodeUpdateRequest(  # type: ignore[call-arg]
        name=name,
        note=note,
        layoutMode=layout_mode,
    )

    if _rate_limiter:
        await _rate_limiter.acquire()

    try:
        node = await client.update_node(node_id, request)
        if _rate_limiter:
            _rate_limiter.on_success()
        return node
    except Exception as e:
        if _rate_limiter and hasattr(e, "__class__") and e.__class__.__name__ == "RateLimitError":
            _rate_limiter.on_rate_limit(getattr(e, "retry_after", None))
        raise


# @beacon[
#   id=server@_resolve_tag_node_id,
#   role=resolve a tag tool's node_id (UUID passthrough, else symbol->UUID),
#   slice_labels=nexus-core-v1,ra-workflowy-cache,f9-f12-handlers,nexus--tags,
#   kind=ast,
# ]
async def _resolve_tag_node_id(node_id: str) -> "tuple[str | None, dict | None]":
    """Resolve the ``node_id`` arg of a tag tool to a real Workflowy UUID.

    Shared by workflowy_add_tag / workflowy_remove_tag / workflowy_rename_tag so
    all three accept EITHER a UUID (unchanged behavior) OR a SYMBOL (function /
    class / AST_QUALNAME / beacon id) in the ``node_id`` position. When the value
    does not look like a UUID, it is run through the SAME symbol-resolution
    pipeline the snippet tools use -- by delegating to the client's
    ``read_uuid_from_symbol`` (itself a thin wrapper over
    ``read_text_snippet_by_symbol(..., return_candidates_only=True)``), so there
    is exactly ONE resolver in the codebase and no duplicated matching logic.

    Returns a ``(resolved_uuid, early_return)`` tuple:
      - ``(uuid, None)``  -> proceed: a single concrete UUID to mutate. For a
        UUID-looking input this is the input verbatim (preserving the existing
        prefix-hallucination tolerance in the downstream update path); for a
        symbol it is the one resolved match.
      - ``(None, dict)``  -> STOP: the caller must return ``dict`` to the agent
        without mutating anything. This is the 0-match (no symbol found) and the
        N-match (ambiguous) case. The dict mirrors the read_uuid_from_symbol
        structured shape (success / match_count / candidates[...]) plus a short
        human-facing ``note``, so an agent gets the disambiguation list (each
        candidate carrying its UUID) and can retry with an exact UUID.
    """
    candidate = (node_id or "").strip()
    client = get_client()

    # Route through the Layer-3 UNIVERSAL boundary resolver with prefer='uuid'
    # and BOTH domains allowed. This is the fix for the originating bug: the
    # OLD code passed a UUID-looking value STRAIGHT THROUGH verbatim on the
    # (false) assumption that "the downstream update_node path keeps its prefix
    # tolerance" -- update_node has ZERO prefix tolerance, so a hallucinated
    # tail (real first segment, fabricated rest -- the dominant real failure)
    # hit a hard API error. Now the UUID leg runs the Layer-1 primitive
    # (exact-hit + shared prefix kernel) FIRST; an exact hit or a unique
    # prefix match resolves; an ambiguous prefix STOPS with candidates; only a
    # fully-unresolved value falls through to the symbol leg (so a symbol name
    # passed in the node_id position still works, exactly as before). The
    # tag tools' (resolved_uuid|None, early_dict|None) contract is preserved
    # verbatim, so the three tools need no changes.
    #
    # This is a RESOLVE-ONLY caller (it does not reuse the cache map after
    # resolution), so it does NOT hand-load nodes_by_id -- it omits it and lets
    # the UUID leg self-load via the shared load_nodes_by_id_from_cache helper (cache-only,
    # no rate-limited refresh). The map self-loads inside; there is no double
    # read because this caller never touches it again.
    if _rate_limiter:
        await _rate_limiter.acquire()
    try:
        outcome = await client.resolve_node_handle(
            candidate,
            allow_uuid=True,
            allow_anchor_point=True,
            allow_symbol=True,
            prefer="uuid",
        )
        if _rate_limiter:
            _rate_limiter.on_success()
    except Exception as e:  # noqa: BLE001
        if _rate_limiter and hasattr(e, "__class__") and e.__class__.__name__ == "RateLimitError":
            _rate_limiter.on_rate_limit(getattr(e, "retry_after", None))
        raise

    if not isinstance(outcome, dict):
        return None, {
            "success": False,
            "error": "Unexpected result from resolve_node_handle while resolving node_id",
            "node_id": candidate,
        }

    resolved = outcome.get("resolved_uuid")
    if resolved:
        via = outcome.get("resolved_via")
        kind = outcome.get("input_kind")
        log_event(
            f"tag tool: node_id {candidate!r} resolved to UUID {resolved} "
            f"(via={via}, input_kind={kind})",
            "TAG",
        )
        return resolved, None

    # No single UUID -> STOP without mutating. Distinguish ambiguous (candidates
    # present) from unresolved (none). Preserve the prior structured early-return
    # shape (success=True, resolved=False, no_op=True, candidates[...], note) so
    # the three tag tools and their agents see an identical payload.
    candidates = outcome.get("candidates") or []
    match_count = int(outcome.get("match_count", len(candidates)) or 0)
    if candidates:
        note = (
            f"node_id {candidate!r} resolved to {match_count} candidates (ambiguous). "
            "Pass an exact UUID (or a more specific symbol) -- see candidates for each UUID. "
            "No tag change was made."
        )
    else:
        note = (
            f"node_id {candidate!r} did not resolve to a UUID (exact/prefix) and matched "
            "no symbol. No tag change was made."
        )
    early = dict(outcome)
    early["success"] = True
    early["resolved"] = False
    early["node_id"] = candidate
    early["no_op"] = True
    early["match_count"] = match_count
    early["candidates"] = candidates
    early["note"] = note
    return None, early


# @beacon[
#   id=server@_resolve_mutator_node_id,
#   role=resolve a mutator tool's node handle via the universal resolver (prefer=uuid, symbol allowed),
#   slice_labels=nexus-core-v1,ra-workflowy-cache,nexus-path-resolution-logic,core-v1-keep,
#   kind=ast,
#   comment=Shared handle-resolution front door for the MUTATOR tools (workflowy_update_node / delete_node / complete_node / uncomplete_node / move_node). Mirrors _resolve_tag_node_id but for mutators: routes the supplied handle through the Layer-3 universal resolver client.resolve_node_handle(prefer='uuid', allow_uuid=True, allow_symbol=True) so a mutator gains the SAME UUID-hallucination grace the tag tools got in Commit 1 (exact hit -> unique prefix -> ambiguous STOP -> symbol fallback) instead of posting a raw node_id to a zero-tolerance REST endpoint. UUID leg self-loads the cache (resolve-only; no map reuse downstream). DIFFERENCE from the tag path: a mutator that cannot identify its target must FAIL LOUDLY, not silently no-op -- so on ambiguous/unresolved this RAISES RuntimeError with actionable guidance (candidates listed on ambiguity) rather than returning a friendly no-op dict. On success returns the single resolved UUID. label is the tool name, used only in messages. The RAW REST client methods (WorkFlowyClientCore.update_node/move_node/...) stay exact-UUID-only by design: resolution belongs at the BOUNDARY (here), not in transport.
# ]
async def _resolve_mutator_node_id(
    node_id: str, *, label: str, required: bool = True
) -> str:
    """Resolve a mutator tool's handle to a concrete UUID.

    Routes ``node_id`` through the universal resolver (prefer='uuid', both
    domains allowed), giving mutators the same UUID-prefix grace + symbol
    acceptance the tag tools have. Unlike the tag path (which returns a
    friendly no-op dict), a mutator that cannot pin a REQUIRED target RAISES --
    silently mutating nothing while reporting success would be worse than a
    loud failure.

    ``required`` (default True): the semantics for the two mutator handle kinds.
      * required=True  -- the primary target (node_id). Must resolve to a
        unique UUID; ambiguity or no-match RAISES ``RuntimeError``.
      * required=False -- an OPTIONAL secondary handle (move_node's parent_id),
        which may legitimately be a NON-node value: ``None``/empty (root) or a
        special target KEY like 'inbox' that is not a UUID and won't resolve
        against the cache. In that mode a unique resolution is adopted, but a
        NO-MATCH passes the ORIGINAL value through UNCHANGED (so special keys /
        root survive); only genuine AMBIGUITY still raises (a prefix that hits
        several nodes is a real mistake, not a special key).
    """
    candidate = (node_id or "").strip()
    if not candidate:
        if not required:
            return node_id  # None/'' -> pass through (root move)
        raise RuntimeError(f"{label}: node_id must be a non-empty string.")
    client = get_client()

    if _rate_limiter:
        await _rate_limiter.acquire()
    try:
        outcome = await client.resolve_node_handle(
            candidate,
            allow_uuid=True,
            allow_anchor_point=True,
            allow_symbol=True,
            prefer="uuid",
        )
        if _rate_limiter:
            _rate_limiter.on_success()
    except Exception as e:  # noqa: BLE001
        if _rate_limiter and hasattr(e, "__class__") and e.__class__.__name__ == "RateLimitError":
            _rate_limiter.on_rate_limit(getattr(e, "retry_after", None))
        raise

    if isinstance(outcome, dict) and outcome.get("resolved_uuid"):
        resolved = outcome["resolved_uuid"]
        if resolved != candidate:
            log_event(
                f"{label}: node_id {candidate!r} resolved to {resolved} "
                f"(via={outcome.get('resolved_via')}, input_kind={outcome.get('input_kind')})",
                "MUTATOR",
            )
        return resolved

    candidates = (outcome or {}).get("candidates") or [] if isinstance(outcome, dict) else []
    if candidates:
        # Ambiguity is a real mistake in BOTH modes (a prefix that hits several
        # nodes is never a legitimate special key), so raise regardless.
        preview = ", ".join(
            f"{c.get('uuid')} ({(c.get('name') or '').strip()[:40]})" for c in candidates[:10]
        )
        raise RuntimeError(
            f"{label}: handle {candidate!r} is ambiguous ({len(candidates)} candidates); "
            f"pass an exact UUID. Candidates: {preview}. No change was made."
        )
    if not required:
        # Optional secondary handle (e.g. move_node parent_id): a no-match is
        # a legitimate special target key ('inbox', ...) -> pass it through
        # unchanged rather than failing.
        return candidate
    raise RuntimeError(
        f"{label}: node_id {candidate!r} did not resolve to a UUID (exact/prefix) and "
        "matched no symbol. No change was made. Check the UUID, or run "
        "workflowy_refresh_nodes_export_cache if you believe the cache is stale."
    )


# @beacon[
#   id=server@_resolve_generic_node_handle,
#   role=resolve a GENERIC Workflowy node handle (UUID/prefix/AP-ID, NO symbol) at a tool boundary,
#   slice_labels=nexus-core-v1,ra-workflowy-cache,nexus-path-resolution-logic,core-v1-keep,
#   kind=ast,
#   comment=Shared boundary front door for the NON-mutating, NON-symbol GENERIC-NODE tools (workflowy_get_node / workflowy_export_node / raw workflowy_etch parent_id / create_anchor parent_uuid). The NARROW sibling of _resolve_mutator_node_id: it routes the handle through resolve_uuid_or_anchor_point_handle (UUID exact -> UUID unique-prefix -> [ap:CORE] AP-ID; ambiguous STOPS, only fully-unresolved falls through), deliberately WITHOUT the source-code SYMBOL domain -- a function name resolving to some mapped node is a footgun when the slot names a plain Workflowy node to read/export/parent. Self-loads the /nodes-export cache (resolve-only; cache-only, no rate-limited refresh). An EXACT-UUID input is returned verbatim after a trivially-successful resolve (no behavior/latency change on the common path). Ambiguous/unresolved RAISES RuntimeError with actionable guidance (candidates on ambiguity) -- the raw REST client methods stay exact-UUID-only, so resolution belongs HERE at the boundary, not in transport. required=False mirrors the mutator variant: a no-match passes the ORIGINAL value through unchanged (for optional slots), only ambiguity still raises.
# ]
async def _resolve_generic_node_handle(
    node_id: str, *, label: str, required: bool = True
) -> str:
    """Resolve a GENERIC Workflowy node handle (UUID / prefix / AP-ID) to a UUID.

    The NARROW, NON-SYMBOL boundary resolver for tools whose node/parent/root
    slot names a plain Workflowy node (read / export / ETCH parent / anchor
    parent) -- where accepting a source-code SYMBOL would be a footgun. Routes
    through :func:`resolve_uuid_or_anchor_point_handle` (UUID exact -> unique
    prefix -> ``[ap:CORE]`` AP-ID; ambiguous stops; only fully-unresolved
    falls through), self-loading the /nodes-export cache (cache-only, no
    rate-limited refresh). The RAW REST client method the caller invokes next
    stays exact-UUID-only by design; resolution belongs at this boundary.

    ``required`` (default True): an unresolved REQUIRED handle RAISES
    ``RuntimeError`` (a read/export/etch that cannot pin its target must fail
    loudly, not act on a guessed node). ``required=False`` mirrors the mutator
    variant: a no-match passes the ORIGINAL value through UNCHANGED (for a slot
    that may legitimately be a non-node value), while genuine AMBIGUITY still
    raises.
    """
    candidate = (node_id or "").strip()
    if not candidate:
        if not required:
            return node_id
        raise RuntimeError(f"{label}: node_id must be a non-empty string.")
    client = get_client()

    from .client.api_client_nexus import resolve_uuid_or_anchor_point_handle

    if _rate_limiter:
        await _rate_limiter.acquire()
    try:
        outcome = resolve_uuid_or_anchor_point_handle(candidate, client=client)
        if _rate_limiter:
            _rate_limiter.on_success()
    except Exception as e:  # noqa: BLE001
        if _rate_limiter and hasattr(e, "__class__") and e.__class__.__name__ == "RateLimitError":
            _rate_limiter.on_rate_limit(getattr(e, "retry_after", None))
        raise

    if isinstance(outcome, dict) and outcome.get("resolved_uuid"):
        resolved = str(outcome["resolved_uuid"])
        if resolved != candidate:
            log_event(
                f"{label}: node handle {candidate!r} resolved to {resolved} "
                f"(via={outcome.get('resolved_via')}, input_kind={outcome.get('input_kind')})",
                "NODE_HANDLE",
            )
        return resolved

    candidates = (outcome or {}).get("candidates") or [] if isinstance(outcome, dict) else []
    if candidates:
        preview = ", ".join(
            f"{c.get('uuid')} ({(c.get('name') or '').strip()[:40]})" for c in candidates[:10]
        )
        raise RuntimeError(
            f"{label}: handle {candidate!r} is ambiguous ({len(candidates)} candidates); "
            f"pass an exact UUID. Candidates: {preview}. No action was taken."
        )
    if not required:
        return candidate
    raise RuntimeError(
        f"{label}: handle {candidate!r} did not resolve to a Workflowy node (exact "
        "UUID, unique UUID-prefix, or [ap:CORE] anchor-point handle). No action was "
        "taken. Check the UUID/AP-ID, or run workflowy_refresh_nodes_export_cache if "
        "you believe the cache is stale."
    )


# Tool: Add Tag(s) to a node's NAME field
@mcp.tool(
    name="workflowy_add_tag",
    description=(
        "Append one or more #tags to the trailing tag region of a Workflowy node's NAME. "
        "Idempotent (skips tags already present). Accepts a single tag string or a list. "
        "Each tag may be passed with or without the leading '#'. Operates ONLY on the "
        "NAME field; never touches the note or any BEACON metadata block. Preserves the "
        "non-tag part of the name byte-for-byte. This is the safe way for an agent to add "
        "tags without risking hallucinated changes to the surrounding name text. Disk-side "
        "synchronization (F12+2 / F12+3) remains orthogonal and is the user's responsibility. "
        "node_id may be a Workflowy UUID (exact or a unique prefix), an [ap:CORE] "
        "anchor-point handle, OR a source-code SYMBOL (function / class / "
        "AST_QUALNAME / beacon id): a non-exact-UUID value is resolved via the shared "
        "handle resolver (UUID-prefix grace, then AP-ID, then the read_uuid_from_symbol "
        "pipeline). If the handle is ambiguous (N matches) or "
        "unresolved (0 matches), NO tag is added and a structured candidates/no-op result "
        "is returned so you can retry with an exact UUID."
    ),
)
# @beacon[
#   id=server@workflowy_add_tag,
#   role=⚡ workflowy_add_tag(node_id: str, tag),
#   slice_labels=nexus-core-v1,ra-workflowy-cache,f9-f12-handlers,nexus--tags,
#   kind=ast,
# ]
async def workflowy_add_tag(
    node_id: str,
    tag: "str | list[str]",
) -> dict:
    """Append one or more #tags to a Workflowy node's NAME.

    Args:
        node_id: The Workflowy UUID of the node to modify.
        tag: A single tag string or a list of tag strings. Each may be passed
            with or without the leading '#'.

    Returns:
        Dict with success / node_id / old_name / new_name / tags_added /
        tags_already_present / no_op.
    """
    client = get_client()

    resolved_id, early = await _resolve_tag_node_id(node_id)
    if early is not None:
        return early
    node_id = resolved_id  # type: ignore[assignment]

    if _rate_limiter:
        await _rate_limiter.acquire()

    try:
        result = await client.workflowy_add_tag(node_id, tag)
        if _rate_limiter:
            _rate_limiter.on_success()
        return result
    except Exception as e:
        if _rate_limiter and hasattr(e, "__class__") and e.__class__.__name__ == "RateLimitError":
            _rate_limiter.on_rate_limit(getattr(e, "retry_after", None))
        raise


# Tool: Remove Tag(s) from a node's NAME field
@mcp.tool(
    name="workflowy_remove_tag",
    description=(
        "Remove one or more #tags from the trailing tag region of a Workflowy node's NAME. "
        "Idempotent (silently no-ops on tags that aren't present). Accepts a single tag "
        "string or a list. Each tag may be passed with or without the leading '#'. "
        "Operates ONLY on the NAME field; never touches the note or any BEACON metadata "
        "block. Preserves the non-tag part of the name byte-for-byte. This is the safe way "
        "for an agent to remove tags without risking hallucinated changes to the surrounding "
        "name text. Disk-side synchronization (F12+2 / F12+3) remains orthogonal and is the "
        "user's responsibility. "
        "node_id may be a Workflowy UUID (exact or a unique prefix), an [ap:CORE] "
        "anchor-point handle, OR a source-code SYMBOL (function / class / "
        "AST_QUALNAME / beacon id): a non-exact-UUID value is resolved via the shared "
        "handle resolver (UUID-prefix grace, then AP-ID, then the read_uuid_from_symbol "
        "pipeline). If the handle is ambiguous (N matches) or "
        "unresolved (0 matches), NO tag is removed and a structured candidates/no-op result "
        "is returned so you can retry with an exact UUID."
    ),
)
# @beacon[
#   id=server@workflowy_remove_tag,
#   role=⚡ workflowy_remove_tag(node_id: str, tag),
#   slice_labels=nexus-core-v1,ra-workflowy-cache,f9-f12-handlers,nexus--tags,
#   kind=ast,
# ]
async def workflowy_remove_tag(
    node_id: str,
    tag: "str | list[str]",
) -> dict:
    """Remove one or more #tags from a Workflowy node's NAME.

    Args:
        node_id: The Workflowy UUID of the node to modify.
        tag: A single tag string or a list of tag strings. Each may be passed
            with or without the leading '#'.

    Returns:
        Dict with success / node_id / old_name / new_name / tags_removed /
        tags_not_present / no_op.
    """
    client = get_client()

    resolved_id, early = await _resolve_tag_node_id(node_id)
    if early is not None:
        return early
    node_id = resolved_id  # type: ignore[assignment]

    if _rate_limiter:
        await _rate_limiter.acquire()

    try:
        result = await client.workflowy_remove_tag(node_id, tag)
        if _rate_limiter:
            _rate_limiter.on_success()
        return result
    except Exception as e:
        if _rate_limiter and hasattr(e, "__class__") and e.__class__.__name__ == "RateLimitError":
            _rate_limiter.on_rate_limit(getattr(e, "retry_after", None))
        raise


# Tool: Rename a Tag on a node's NAME field
@mcp.tool(
    name="workflowy_rename_tag",
    description=(
        "Rename a single #tag (old_tag -> new_tag) in the trailing tag region of a "
        "Workflowy node's NAME, for THIS node only. This is NOT a document-wide "
        "find/replace — it renames the tag on the one given node (hence 'rename', not "
        "'update'). Idempotent and sanity-checked: no-op when old_tag is absent or when "
        "old_tag == new_tag; if old_tag appears multiple times it collapses to a single "
        "renamed tag; if new_tag is already present it simply removes old_tag (never "
        "duplicating new_tag); the renamed tag keeps the position of the first old_tag "
        "occurrence. Each tag may be passed with or without the leading '#'. Operates "
        "ONLY on the NAME field; never touches the note or any BEACON metadata block. "
        "Preserves the non-tag part of the name byte-for-byte. Disk-side synchronization "
        "(F12+2 / F12+3) remains orthogonal and is the user's responsibility. "
        "node_id may be a Workflowy UUID (exact or a unique prefix), an [ap:CORE] "
        "anchor-point handle, OR a source-code SYMBOL (function / class / "
        "AST_QUALNAME / beacon id): a non-exact-UUID value is resolved via the shared "
        "handle resolver (UUID-prefix grace, then AP-ID, then the read_uuid_from_symbol "
        "pipeline). If the handle is ambiguous (N matches) or "
        "unresolved (0 matches), NO rename is performed and a structured candidates/no-op "
        "result is returned so you can retry with an exact UUID."
    ),
)
# @beacon[
#   id=server@workflowy_rename_tag,
#   role=workflowy_rename_tag,
#   slice_labels=nexus-core-v1,ra-workflowy-cache,f9-f12-handlers,nexus--tags,
#   kind=ast,
# ]
async def workflowy_rename_tag(
    node_id: str,
    old_tag: str,
    new_tag: str,
) -> dict:
    """Rename a single #tag (old_tag -> new_tag) on ONE Workflowy node's NAME.

    Per-node sibling of workflowy_add_tag / workflowy_remove_tag. NOT a
    document-wide rename — it only affects the given node.

    Args:
        node_id: The Workflowy UUID of the node to modify.
        old_tag: The existing tag to rename (with or without '#').
        new_tag: The replacement tag (with or without '#').

    Returns:
        Dict with success / node_id / old_name / new_name / old_tag / new_tag /
        renamed / old_occurrences_removed / new_tag_already_present / no_op.
    """
    client = get_client()

    resolved_id, early = await _resolve_tag_node_id(node_id)
    if early is not None:
        return early
    node_id = resolved_id  # type: ignore[assignment]

    if _rate_limiter:
        await _rate_limiter.acquire()

    try:
        result = await client.workflowy_rename_tag(node_id, old_tag, new_tag)
        if _rate_limiter:
            _rate_limiter.on_success()
        return result
    except Exception as e:
        if _rate_limiter and hasattr(e, "__class__") and e.__class__.__name__ == "RateLimitError":
            _rate_limiter.on_rate_limit(getattr(e, "retry_after", None))
        raise


# Tool: Get Node (single node by UUID)
@mcp.tool(
    name="workflowy_get_node",
    description=(
        "Retrieve a single WorkFlowy node (name, note, and metadata for that one "
        "node only — does NOT return children). node_id may be a Workflowy UUID "
        "(exact or a unique prefix) OR an [ap:CORE] anchor-point handle (not a "
        "source-code symbol slot); an ambiguous handle returns a disambiguation "
        "list. For reading whole subtrees, prefer workflowy_glimpse (GLIMPSE) or "
        "workflowy_scry (SCRY); this is the lightweight single-node lookup."
    ),
)
# @beacon[
#   id=server@get_node,
#   role=⚡ get_node(node_id: str),
#   slice_labels=nexus-core-v1,core-v1-keep,
#   kind=ast,
# ]
async def get_node(
    node_id: str,
) -> WorkFlowyNode:
    """Retrieve a single WorkFlowy node by UUID.

    Returns the node's own name/note/metadata only (not its children). Use
    GLIMPSE or SCRY when you need a full subtree.

    Args:
        node_id: The UUID of the node to retrieve.

    Returns:
        The requested WorkFlowy node.
    """
    client = get_client()

    # Resolve the handle at the boundary via the narrow generic-node resolver
    # (UUID / unique prefix / [ap:CORE] AP-ID; NO symbol) BEFORE the raw read --
    # get_node targets a plain Workflowy node, so a code-symbol slot would be a
    # footgun. Ambiguous/unresolved raises; the raw client.get_node stays
    # exact-UUID-only.
    node_id = await _resolve_generic_node_handle(node_id, label="workflowy_get_node")

    if _rate_limiter:
        await _rate_limiter.acquire()

    try:
        node = await client.get_node(node_id)
        if _rate_limiter:
            _rate_limiter.on_success()
        return node
    except Exception as e:
        if _rate_limiter and hasattr(e, "__class__") and e.__class__.__name__ == "RateLimitError":
            _rate_limiter.on_rate_limit(getattr(e, "retry_after", None))
        raise


# Tool: List Nodes (Base - Deprecated)
# UNREGISTERED (open-source cleanup): GLIMPSE/SCRY supersede this flat one-level
# /nodes API lister. Source kept as a stub for reference; decorator removed.
# @beacon[
#   id=server@list_nodes_base,
#   role=⚡ list_nodes_base(parent_id),
#   slice_labels=nexus-core-v1,core-v1-keep,
#   kind=ast,
# ]
async def list_nodes_base(parent_id: str | None = None) -> dict:
    """Deprecated - use GLIMPSE instead."""
    raise ValueError("""⚠️ FUNCTION RENAMED

The function 'workflowy_list_nodes' has been renamed to 'workflowy_list_nodes__WARNING__prefer_glimpse'.

BUT MORE IMPORTANTLY: Use workflowy_glimpse (GLIMPSE command) instead!

✅ RECOMMENDED:
  workflowy_glimpse(node_id="...")
  
Returns: {"root": {...}, "children": [...]} with complete tree structure.

GLIMPSE is better:
- Gets full nested tree (not just direct children)
- Gets root node metadata
- More efficient

📚 Build the GLIMPSE habit!
""")

# Tool: List Nodes (With Warning)
# UNREGISTERED (open-source cleanup): removed the ugly __WARNING__ tool surface.
# Source kept as a stub for reference; decorator intentionally removed.
# @beacon[
#   id=server@list_nodes,
#   role=⚡ list_nodes(parent_id, secret_code),
#   slice_labels=nexus-core-v1,core-v1-keep,
#   kind=ast,
# ]
async def list_nodes(
    parent_id: str | None = None,
    secret_code: str | None = None,
) -> dict:
    """List WorkFlowy nodes.

    Args:
        parent_id: ID of parent node to list children for
                   (omit or pass None to list root nodes - parameter won't be sent to API)
        secret_code: Authorization code from Dan (required for WARNING functions)

    Returns:
        Dictionary with 'nodes' list and 'total' count
    """
    # 🔐 SECRET CODE VALIDATION
    is_valid, error = validate_secret_code(secret_code, "workflowy_list_nodes__WARNING__prefer_glimpse")
    if not is_valid:
        raise ValueError(error)
    
    client = get_client()

    request = NodeListRequest(  # type: ignore[call-arg]
        parentId=parent_id,
    )

    if _rate_limiter:
        await _rate_limiter.acquire()

    try:
        nodes, total = await client.list_nodes(request)
        if _rate_limiter:
            _rate_limiter.on_success()
        return {
            "nodes": [node.model_dump() for node in nodes],
            "total": total,
            "_warning": "⚠️ For reading multiple nodes or full trees, use workflowy_glimpse (GLIMPSE) instead for efficiency"
        }
    except Exception as e:
        if _rate_limiter and hasattr(e, "__class__") and e.__class__.__name__ == "RateLimitError":
            _rate_limiter.on_rate_limit(getattr(e, "retry_after", None))
        raise


# Tool: Delete Node
@mcp.tool(
    name="workflowy_delete_node",
    description=(
        "Delete a WorkFlowy node and all its children. node_id may be a Workflowy "
        "UUID (exact or a unique prefix), an [ap:CORE] anchor-point handle, OR a "
        "source-code SYMBOL (function / class / AST_QUALNAME / beacon id); it is "
        "resolved to a single node before the delete. An ambiguous or unresolved "
        "handle deletes NOTHING and fails loudly (with candidates on ambiguity)."
    ),
)
# @beacon[
#   id=server@delete_node,
#   role=delete_node,
#   slice_labels=nexus-core-v1,
#   kind=ast,
# ]
async def delete_node(node_id: str) -> dict:
    """Delete a WorkFlowy node and all its children.

    Args:
        node_id: The ID of the node to delete

    Returns:
        Dictionary with success status
    """
    client = get_client()

    node_id = await _resolve_mutator_node_id(node_id, label="workflowy_delete_node")

    if _rate_limiter:
        await _rate_limiter.acquire()

    try:
        success = await client.delete_node(node_id)
        if _rate_limiter:
            _rate_limiter.on_success()
        return {"success": success, "deleted_id": node_id}
    except Exception as e:
        if _rate_limiter and hasattr(e, "__class__") and e.__class__.__name__ == "RateLimitError":
            _rate_limiter.on_rate_limit(getattr(e, "retry_after", None))
        raise


# Tool: Complete Node
@mcp.tool(
    name="workflowy_complete_node",
    description=(
        "Mark a WorkFlowy node as completed. node_id may be a Workflowy UUID (exact "
        "or a unique prefix), an [ap:CORE] anchor-point handle, OR a source-code "
        "SYMBOL (function / class / AST_QUALNAME / beacon id); it is resolved to a "
        "single node before completing. An ambiguous or unresolved handle makes NO "
        "change and fails loudly (with candidates on ambiguity)."
    ),
)
# @beacon[
#   id=server@complete_node,
#   role=⚡ complete_node(node_id: str),
#   slice_labels=nexus-core-v1,core-v1-keep,
#   kind=ast,
# ]
async def complete_node(node_id: str) -> WorkFlowyNode:
    """Mark a WorkFlowy node as completed.

    Args:
        node_id: The ID of the node to complete

    Returns:
        The updated WorkFlowy node
    """
    client = get_client()

    node_id = await _resolve_mutator_node_id(node_id, label="workflowy_complete_node")

    if _rate_limiter:
        await _rate_limiter.acquire()

    try:
        node = await client.complete_node(node_id)
        if _rate_limiter:
            _rate_limiter.on_success()
        return node
    except Exception as e:
        if _rate_limiter and hasattr(e, "__class__") and e.__class__.__name__ == "RateLimitError":
            _rate_limiter.on_rate_limit(getattr(e, "retry_after", None))
        raise


# Tool: Uncomplete Node
@mcp.tool(
    name="workflowy_uncomplete_node",
    description=(
        "Mark a WorkFlowy node as not completed. node_id may be a Workflowy UUID "
        "(exact or a unique prefix), an [ap:CORE] anchor-point handle, OR a "
        "source-code SYMBOL (function / class / AST_QUALNAME / beacon id); it is "
        "resolved to a single node before uncompleting. An ambiguous or unresolved "
        "handle makes NO change and fails loudly (with candidates on ambiguity)."
    ),
)
# @beacon[
#   id=server@uncomplete_node,
#   role=⚡ uncomplete_node(node_id: str),
#   slice_labels=nexus-core-v1,core-v1-keep,
#   kind=ast,
# ]
async def uncomplete_node(node_id: str) -> WorkFlowyNode:
    """Mark a WorkFlowy node as not completed.

    Args:
        node_id: The ID of the node to uncomplete

    Returns:
        The updated WorkFlowy node
    """
    client = get_client()

    node_id = await _resolve_mutator_node_id(node_id, label="workflowy_uncomplete_node")

    if _rate_limiter:
        await _rate_limiter.acquire()

    try:
        node = await client.uncomplete_node(node_id)
        if _rate_limiter:
            _rate_limiter.on_success()
        return node
    except Exception as e:
        if _rate_limiter and hasattr(e, "__class__") and e.__class__.__name__ == "RateLimitError":
            _rate_limiter.on_rate_limit(getattr(e, "retry_after", None))
        raise


# Tool: Move Node
@mcp.tool(
    name="workflowy_move_node",
    description=(
        "Move a WorkFlowy node to a new parent. node_id may be a Workflowy UUID "
        "(exact or a unique prefix), an [ap:CORE] anchor-point handle, OR a "
        "source-code SYMBOL (function / class / AST_QUALNAME / beacon id); it is "
        "resolved to a single node before the move (ambiguous/unresolved fails "
        "loudly, moving nothing). parent_id likewise accepts a UUID / UUID-prefix / "
        "[ap:CORE] handle / symbol, OR a special target key such as 'inbox', OR "
        "None for root; a special key or None passes through unchanged."
    ),
)
# @beacon[
#   id=server@move_node,
#   role=⚡ move_node(node_id: str, parent_id, position: str),
#   slice_labels=nexus-core-v1,core-v1-keep,
#   kind=ast,
# ]
async def move_node(
    node_id: str,
    parent_id: str | None = None,
    position: str = "top",
) -> bool:
    """Move a node to a new parent.
    
    Args:
        node_id: The ID of the node to move
        parent_id: The new parent node ID (UUID, target key like 'inbox', or None for root)
        position: Where to place the node ('top' or 'bottom', default 'top')
        
    Returns:
        True if move was successful
    """
    client = get_client()

    # BOTH handles resolve through the universal resolver. node_id is REQUIRED
    # (must pin a unique node). parent_id is OPTIONAL: None/'' means root and a
    # special target key (e.g. 'inbox') is not a node UUID -- required=False so
    # those pass through unchanged, while a real (possibly hallucinated-tail)
    # parent UUID still gets prefix grace. Ambiguity on either raises.
    node_id = await _resolve_mutator_node_id(node_id, label="workflowy_move_node (node_id)")
    parent_id = await _resolve_mutator_node_id(
        parent_id, label="workflowy_move_node (parent_id)", required=False
    )

    if _rate_limiter:
        await _rate_limiter.acquire()

    try:
        success = await client.move_node(node_id, parent_id, position)
        if _rate_limiter:
            _rate_limiter.on_success()
        return success
    except Exception as e:
        if _rate_limiter and hasattr(e, "__class__") and e.__class__.__name__ == "RateLimitError":
            _rate_limiter.on_rate_limit(getattr(e, "retry_after", None))
        raise

# @beacon-close[
#   id=svcv1@compat-warning-layer,
# ]
# CORE V1 KEEPER:
# Export-node and explicit nodes-export cache refresh are core utilities around
# the public Workflowy surface and cached Ether semantics.
# @beacon[
#   id=svcv1@export-and-cache-core,
#   role=core keeper: export-node and explicit nodes-export cache utilities,
#   slice_labels=nexus-portability,nexus-core-v1,
#   kind=span,
#   show_span=false,
# ]
# Tool: Export Nodes
@mcp.tool(
    name="workflowy_export_node",
    description=(
        "Export a WorkFlowy node with all its children. node_id may be a Workflowy "
        "UUID (exact or a unique prefix) OR an [ap:CORE] anchor-point handle (not a "
        "source-code symbol slot); omit it entirely to export ALL nodes. An "
        "ambiguous handle returns a disambiguation list."
    ),
)
# @beacon[
#   id=server@export_node,
#   role=⚡ export_node(node_id),
#   slice_labels=nexus-core-v1,core-v1-keep,
#   kind=ast,
# ]
async def export_node(
    node_id: str | None = None,
) -> dict:
    """Export all nodes or filter to specific node's subtree.

    Args:
        node_id: ID of the node to export (omit to export all nodes).
                 If provided, exports only that node and all its descendants.

    Returns:
        Dictionary containing 'nodes' list with exported node data.
        Rate limit: 1 request per minute for full export.
    """
    client = get_client()

    # Resolve the handle at the boundary (UUID / unique prefix / [ap:CORE]
    # AP-ID; NO symbol) BEFORE the raw export. node_id is OPTIONAL here: None /
    # '' means "export ALL nodes", so only resolve when a handle was actually
    # supplied -- a bare export-all must pass straight through untouched.
    if node_id is not None and str(node_id).strip():
        node_id = await _resolve_generic_node_handle(
            node_id, label="workflowy_export_node"
        )

    if _rate_limiter:
        await _rate_limiter.acquire()

    try:
        data = await client.export_nodes(node_id)
        if _rate_limiter:
            _rate_limiter.on_success()
        return data
    except Exception as e:
        if _rate_limiter and hasattr(e, "__class__") and e.__class__.__name__ == "RateLimitError":
            _rate_limiter.on_rate_limit(getattr(e, "retry_after", None))
        raise


@mcp.tool(
    name="workflowy_refresh_nodes_export_cache",
    description=(
        "Force a fresh /nodes-export snapshot and update the local cache used "
        "by NEXUS and the UUID Navigator."
    ),
)
# @beacon[
#   id=auto-beacon@workflowy_refresh_nodes_export_cache-4u9w,
#   role=⚡ workflowy_refresh_nodes_export_cache(),
#   slice_labels=ra-workflowy-cache,core-v1-keep,
#   kind=ast,
# ]
async def workflowy_refresh_nodes_export_cache() -> dict:
    """Explicitly refresh the cached /nodes-export snapshot.

    This is primarily useful after large out-of-band edits in Workflowy
    desktop, or when you want to be certain the cache reflects the latest
    ETHER state before running NEXUS or UUID Navigator operations.
    """
    client = get_client()

    if _rate_limiter:
        await _rate_limiter.acquire()

    try:
        result = await client.refresh_nodes_export_cache()
        if _rate_limiter:
            _rate_limiter.on_success()
        return result
    except Exception as e:  # noqa: BLE001
        return {"success": False, "error": str(e)}


# Tool: NEXUS PING (no-op health check; touches nothing)
@mcp.tool(
    name="nexus_ping",
    description=(
        "No-op health check for the NEXUS MCP server. Returns package version, "
        "install path, Python interpreter path, process id, and the count of "
        "registered MCP tools. Does NOT touch Workflowy, disk caches, the "
        "WebSocket bridge, or any source file. Safe to call at any time; "
        "primarily intended for verifying that a fresh `pip install` resolved "
        "correctly and that FastMCP successfully registered all tools."
    ),
)
# @beacon[
#   id=server@nexus_ping,
#   role=⚡ nexus_ping(),
#   slice_labels=core-v1-keep,nexus-loading-flow,
#   kind=ast,
#   comment=Pure-Python no-op MCP tool for venv/install validation. Proves package import + FastMCP tool registration + JSON-RPC dispatch all work end-to-end without touching any external system.
# ]
async def nexus_ping() -> dict:
    """Lightweight liveness and install-validation check.

    Returns a small payload describing the running MCP server process:
    package name, package version, on-disk install path of the loaded
    package, the Python interpreter that's running it, the process id,
    and the number of MCP tools currently registered on the FastMCP
    instance.

    No external systems are touched:
      - No Workflowy API call.
      - No /nodes-export cache read or refresh.
      - No filesystem access beyond resolving the loaded package's own
        ``__file__`` path.
      - No WebSocket activity.

    Use cases:
      - Verify that a fresh ``pip install`` of workflowy-nexus-mcp-tools
        resolved correctly and the package is importable.
      - Verify that FastMCP successfully registered every ``@mcp.tool``
        decorator at startup (a non-zero ``registered_tool_count`` proves
        registration ran).
      - Verify which copy of the package is actually loaded when multiple
        installations exist on the same machine (e.g. comparing a fresh
        venv install against a long-standing editable install).
      - End-to-end smoke test that JSON-RPC dispatch is working between
        the MCP host/connector and this server process.
    """
    import os as _os
    import sys as _sys
    from pathlib import Path as _Path

    import workflowy_mcp as _wfm_pkg

    # Best-effort registered-tool count. FastMCP versions vary in how
    # tools are exposed on the instance; try a few known shapes and fall
    # back to None rather than raising.
    registered_tool_count: int | None = None
    try:
        tool_manager = getattr(mcp, "_tool_manager", None)
        if tool_manager is not None:
            tools_attr = getattr(tool_manager, "_tools", None)
            if tools_attr is None:
                tools_attr = getattr(tool_manager, "tools", None)
            if tools_attr is not None:
                try:
                    registered_tool_count = len(tools_attr)
                except TypeError:
                    registered_tool_count = None
        if registered_tool_count is None:
            # FastMCP >= some-version exposes list_tools() as an async helper.
            list_tools = getattr(mcp, "list_tools", None)
            if callable(list_tools):
                tools_list = await list_tools()
                try:
                    registered_tool_count = len(tools_list)
                except TypeError:
                    registered_tool_count = None
    except Exception:  # noqa: BLE001 - never let ping fail
        registered_tool_count = None

    try:
        package_path = str(_Path(_wfm_pkg.__file__).resolve().parent)
    except Exception:  # noqa: BLE001
        package_path = "<unknown>"

    return {
        "ok": True,
        "package_name": "workflowy_mcp",
        "package_version": getattr(_wfm_pkg, "__version__", "<unknown>"),
        "package_path": package_path,
        "python_executable": _sys.executable,
        "python_version": _sys.version.split()[0],
        "pid": _os.getpid(),
        "registered_tool_count": registered_tool_count,
    }


# Tool: BROKER STATUS (observability; answered by the broker itself)
@mcp.tool(
    name="workflowy_broker_status",
    description=(
        "Live observability snapshot of the GLIMPSE broker's routing registries "
        "-- the surface that makes ghost-endpoint / wrong-tab / no-primary-worker "
        "problems visible at a glance. Answered by the BROKER PROCESS itself (it "
        "owns the registries), like ping/pong, so it works even with zero browser "
        "tabs connected. Returns: browser_connections (connection_id, is_legacy, "
        "ws_open, endpoint_count); endpoints (endpoint_id, alias, title, url, "
        "connection_id, seconds_since_seen, is_default) -- one row per live "
        "Workflowy tab; default_endpoint_id (the user-designated default GLIMPSE "
        "tab, or null); mcp_clients (client_id, ws_open, is_primary) -- one row "
        "per connected MCP server; primary_mcp_id (which MCP server executes "
        "browser-initiated Direction-B work); and pending_request_count. Touches "
        "NO tab DOM, NO Workflowy API, NO disk cache -- a pure in-memory read of "
        "the broker's state."
    ),
)
# @beacon[
#   id=server@workflowy_broker_status,
#   role=⚡ workflowy_broker_status(),
#   slice_labels=ra-websocket,nexus--broker,core-v1-keep,
#   kind=ast,
#   comment=MCP tool wrapper for broker observability. Acquires the MCP<->broker connection (grace-wait, same as GLIMPSE) and issues the broker_status Direction-A read, which the broker answers directly from its live registries. Fails soft with a structured {success:false,error} when the broker is unreachable (never raises), since this is a diagnostic surface an agent may call precisely when something is wrong.
# ]
async def workflowy_broker_status() -> dict:
    """Return the GLIMPSE broker's live routing-registry snapshot.

    This is the observability surface whose ABSENCE made the single-tab
    ghost-endpoint routing bug hard to diagnose: it shows every browser
    connection, every endpoint (with liveness age + whether it is the default
    GLIMPSE tab), and every MCP client (with the primary-worker designation).
    The broker answers it directly from memory, so it is safe to call at any
    time and works even when no browser tab is connected.
    """
    client = get_client()
    ws_conn, ws_queue = await get_ws_connection_with_grace_wait()
    if not (ws_conn and ws_queue):
        return {
            "success": False,
            "error": (
                "No connection to the GLIMPSE broker (this MCP server is not "
                "currently attached). The broker may be down, or this server "
                "is mid-reconnect -- retry shortly."
            ),
        }
    try:
        snapshot = await client.get_broker_status(
            ws_connection=ws_conn,
            ws_queue=ws_queue,
        )
        result = {"success": True}
        result.update(snapshot)
        return result
    except Exception as e:  # noqa: BLE001
        return {"success": False, "error": str(e)}


# @beacon-close[
#   id=svcv1@export-and-cache-core,
# ]
# CORE V1 KEEPER:
# This late-file surface contains the shared human-agent context tools: markdown
# export, GLIMPSE/SCRY, ETCH, snippet tools, beacon refresh, async cartographer
# refresh, and the outline resource. Keep in Core v1 if packaging remains clean.
# @beacon[
#   id=svcv1@shared-context-surface,
#   role=core keeper: shared context loading, snippet, etch, and cartographer wrapper surface,
#   slice_labels=nexus-portability,nexus-core-v1,
#   kind=span,
#   show_span=false,
# ]
# Tool: Generate Markdown from JSON
# UNREGISTERED (open-source cleanup): out-of-date; no longer exposed as an MCP tool.
# Source kept as a stub for reference; decorator intentionally removed.
# @beacon[
#   id=server@generate_markdown,
#   role=ƒ generate_markdown(json_file: str),
#   slice_labels=nexus-core-v1,core-v1-keep,
#   kind=ast,
# ]
def generate_markdown(
    json_file: str,
) -> dict:
    """Convert JSON file to Markdown format.
    
    Use after editing JSON with Quill scroll to create Markdown for PARALLAX review.

    Args:
        json_file: Absolute path to JSON file.

    Returns:
        Dictionary with success status and markdown file path.
    """
    client = get_client()
    return client.generate_markdown_from_json(json_file)


# @beacon[
#   id=slice-groups@since-window-units,
#   slice_labels=f8-expand,nexus--glimpse-extension,nexus--md-preview,core-v1-keep,
#   kind=ast,
#   comment=GLIMPSE `since` Form-A window PARSER. Parses a time-window token into a duration in SECONDS (timestamps are epoch-seconds). Accepts a unit-suffixed integer/float -- s(econds) m(inutes) h(ours) d(ays) w(eeks) -- e.g. '3d','1w','12h','90m','45s'; a BARE number is interpreted as DAYS ('7' == '7d'), the common case. Whitespace-tolerant, case-insensitive. Returns None for a blank/None/garbage/non-positive token so the caller can raise an actionable error. Pure. | GLIMPSE `since` PRUNE -- the shared leaf-branch filter run LAST (after Phase1/2/3 AND after the timestamp reorder), on the already-final sorted forest. Decomposes the forest into root->leaf branches (same DFS the sort uses), keeps a branch iff its branch-date (via the SHARED _branch_timestamp_key_static -- created=leaf createdAt, modified=branch-max modifiedAt, IDENTICAL to the sort) is beyond the pivot: ascending -> STRICTLY GREATER than pivot (most-recent tail; the pivot node itself excluded, everything newer kept); descending -> STRICTLY LESS than pivot (the commensurate 'oldest tail', a don't-care corner but done right). A branch with no resolvable date is DROPPED (can't prove it's in the window). Then trie-merges the surviving branches back into a tree via the SAME _reorder pass with sort_by carried through, so straddled ancestors re-emit exactly as in the unfiltered render. Returns a NEW forest (inputs untouched); empty list when nothing survives.,
# ]
# ``_SINCE_UNIT_SECONDS`` (the duration-unit table) and ``_parse_since_window``
# (the Form-A `since` token grammar) now live in the PURE module
# ``glimpse_since_policy`` and are imported at the top of this file as
# ``_SINCE_UNIT_SECONDS`` / ``_parse_since_window``. They were extracted (with
# the timestamp-sort + `since` tree transforms) so the server-side cache path
# and the client-side live-DOM path share ONE implementation instead of the
# byte-for-byte twins GPT-5.5 flagged; the twins existed only because
# ``api_client_nexus`` importing from ``server`` would form a client<-server
# import cycle, which the standalone pure module dissolves. The names are still
# used verbatim below (delegating wrappers), so nothing downstream changed.


def _prune_tree_since(
    nodes: list[dict[str, Any]] | None,
    *,
    pivot_ts: int | None,
    sort_by: str | None,
    direction: str,
    cache_by_id: dict[str, dict[str, Any]] | None,
) -> list[dict[str, Any]] | None:
    """Prune an already-final, already-sorted forest to the `since` window.

    Runs LAST -- after Phase 1/2/3 built the final visible set and the
    timestamp reorder ordered it. Keeps only leaf branches whose branch-date
    (computed with the SAME rule the sort uses,
    :meth:`WorkFlowyClientNexus._branch_timestamp_key_static`) lies beyond the
    pivot: ascending keeps ``branch_date > pivot`` (the most-recent tail, pivot
    node excluded); descending keeps ``branch_date < pivot`` (the commensurate
    oldest tail). A branch whose date can't be resolved is dropped. Surviving
    branches are re-merged into a tree by delegating to
    :func:`glimpse_since_policy.reorder_tree_by_timestamp` (so straddled
    ancestors re-emit their leaders exactly as in the full render). Returns a
    NEW forest; ``[]`` when nothing survives.

    DELEGATES to the pure ``glimpse_since_policy.prune_tree_since`` -- the SAME
    implementation the client-side live-DOM path now calls, so cache-sourced
    and live-DOM `since` behavior are identical by construction. (This ended
    the server/client twin duplication; the pure module has no upstream
    dependency on this file, so there is no import cycle.)
    """
    return _since_prune_tree_since(
        nodes,
        pivot_ts=pivot_ts,
        sort_by=sort_by,
        direction=direction,
        cache_by_id=cache_by_id,
    )


# @beacon[
#   id=slice-groups@since-form-a-pivot,
#   slice_labels=f8-expand,nexus--glimpse-extension,nexus--md-preview,core-v1-keep,
#   kind=ast,
#   comment=GLIMPSE `since` Form-A (time-window) PIVOT. Data-relative leading edge (Dan): the pivot is the branch-date of the MOST RECENT leaf branch in the ALREADY-FINAL forest (ascending) minus the window -- so 'last 1 week' on data whose newest branch is 2 years old means the week ENDING at that 2-year-old edge, NOT wall-clock now. Descending flips to the OLDEST edge plus the window (the don't-care commensurate corner). Uses the SHARED _branch_timestamp_key_static for every branch date so it matches the sort. Returns the pivot epoch-seconds, or None if no branch has a resolvable date (caller then returns the tree unfiltered rather than erroring on empty data).
# ]
def _compute_since_window_pivot(
    nodes: list[dict[str, Any]] | None,
    *,
    window_seconds: int,
    sort_by: str | None,
    direction: str,
    cache_by_id: dict[str, dict[str, Any]] | None,
) -> int | None:
    """Form-A pivot: data leading-edge branch-date offset by the window.

    The window is anchored to the DATA, not wall-clock: ascending -> the
    newest branch-date in the final forest minus ``window_seconds``;
    descending -> the oldest branch-date plus ``window_seconds``. Returns
    ``None`` when no branch has a resolvable date.

    DELEGATES to the pure ``glimpse_since_policy.compute_since_window_pivot``
    -- the SAME implementation the client-side live-DOM path now calls.
    """
    return _since_compute_window_pivot(
        nodes,
        window_seconds=window_seconds,
        sort_by=sort_by,
        direction=direction,
        cache_by_id=cache_by_id,
    )


# @beacon[
#   id=slice-groups@curated-high-water-mark,
#   slice_labels=f8-expand,nexus--glimpse-extension,nexus--md-preview,core-v1-keep,
#   kind=ast,
#   comment=GLIMPSE `since="curated"` FORM-B PIVOT (the self-maintaining curation cursor). Walks the /nodes-export cache subtree under root_uuid, finds every node that has been CURATED = carries any tag matching an active slice prefix INCLUDING --deprecated/--suppress variants (via node_is_curated_for_prefixes -- deliberately looser than slice MEMBERSHIP, because deprecating/suppressing a tag is itself a curation act the user must not re-encounter). For each curated node it computes that node's branch-date using the SAME rule the sort uses (_branch_timestamp_key_static over the node's root->leaf cache path: created=the curated node's own createdAt; modified=branch-max modifiedAt down to it), and returns the MAX (ascending; MIN for descending) = the high-water mark. Everything strictly newer than this in the shared-tail prune is the UNCURATED tail. Returns None when NOTHING under root is curated yet (no group tag anywhere) so the tail shows the whole subtree (all of it is 'new since last curated'). Cache-only; pure aside from the cache read.
# ]
def _compute_curated_high_water_mark(
    *,
    cache_by_id: dict[str, dict[str, Any]],
    root_uuid: str,
    active_prefixes: list[str],
    sort_by: str | None,
    direction: str,
) -> int | None:
    """Form-B pivot: branch-date of the most-recent CURATED node under root.

    A node is "curated" iff it carries any tag matching an active prefix,
    including ``--deprecated`` / ``--suppress`` variants (see
    :func:`node_is_curated_for_prefixes` -- looser than slice membership on
    purpose). For each curated node we compute its branch-date with the SAME
    rule the sort/prune use (:meth:`WorkFlowyClientNexus._branch_timestamp_
    key_static` over its root->leaf cache path) and return the extremum
    (max ascending / min descending). Returns ``None`` when nothing under
    root is curated (no high-water mark -> the whole subtree is the uncurated
    tail).

    DELEGATES to the pure ``glimpse_since_policy.compute_curated_high_water_mark``,
    injecting ``node_is_curated_for_prefixes`` (bound to ``active_prefixes``) as
    the ``curated_predicate``. Passing the predicate IN keeps the pure module
    free of any ``f8_slice_policy`` import (no import cycle); the curation rule
    -- looser than slice membership on purpose, so ``--deprecated`` /
    ``--suppress`` variants still count as curated -- is unchanged.
    """
    def _curated_predicate(name: str, note: str) -> bool:
        return node_is_curated_for_prefixes(name, active_prefixes, note=note)

    return _since_compute_curated_high_water_mark(
        cache_by_id=cache_by_id,
        root_uuid=root_uuid,
        curated_predicate=_curated_predicate,
        sort_by=sort_by,
        direction=direction,
    )


# @beacon[
#   id=slice-groups@_render_cache_subtree_glimpse,
#   role=_render_cache_subtree_glimpse(spec, final_subtree, cache_by_id, output_file, source_meta, since_pivot_ts, since_form),
#   slice_labels=f8-expand,nexus--glimpse-extension,nexus--md-preview,core-v1-keep,
#   kind=ast,
#   comment=SHARED render/sort/write tail for EVERY cache-sourced GLIMPSE (slice-group AND bare-root_uuid). Given an ALREADY-FINAL cache subtree, it computes node_count/depth, seeds the zoom-proof in_non_md_file regime via _root_in_non_md_file_from_cache, optionally reorders by timestamp (_reorder_tree_by_timestamp), THEN applies the optional `since` recent-tail/curation-cursor prune (Form A: data-leading-edge window via _compute_since_window_pivot; Form B: an explicit since_pivot_ts computed upstream from the slice group's curated set) via _prune_tree_since -- run LAST, on the final sorted forest, per Dan -- renders through the SAME composer the live-DOM GLIMPSE uses (_build_markdown_preview_from_tree in markdown mode, _annotate_preview_ids_and_build_tree in full mode), performs the optional single-compact-.md disk write (full-mode disk export is intentionally caller-guarded, not here), and returns the payload -- merging in the caller's source_meta (_source + any source-specific keys like group_id/group_name/warnings) plus a since_applied echo. `since` requires an active sort (created|modified); a caller passing since with sort_by=None is a bug guarded upstream. Deliberately knows NOTHING about slice-group or root_uuid RESOLUTION.
# ]
def _render_cache_subtree_glimpse(
    *,
    spec: RenderProjectionSpec,
    final_subtree: dict[str, Any],
    cache_by_id: dict[str, dict[str, Any]],
    output_file: str | None,
    source_meta: dict[str, Any],
    since_pivot_ts: int | None = None,
    since_form: str | None = None,
    body_suppressed_ids: list[str] | set[str] | None = None,
) -> dict:
    """Render + (optionally) disk-write an already-final cache subtree.

    ``body_suppressed_ids`` (ap:DEPBOD): the Phase-2 DERIVED set of surviving
    ``--deprecated`` node UUIDs whose NOTE BODY the composer must withhold
    (header-only). It is an OPERAND (a derived projection fact, like
    ``since_pivot_ts``), NOT a spec field -- so it is passed as a keyword here
    and threaded straight into ``_build_markdown_preview_from_tree`` in the
    markdown branch. Only the SLICE originator has a Phase-2 ``plan`` and passes
    it (``plan['body_suppressed_ids']``); the bare-root dump and Lightning Rod
    originators pass None (they never run Phase 2), so their behavior is
    byte-for-byte unchanged. It is deliberately ignored in FULL/UUID mode (the
    preview-tree renderer has no body concept).

    The SINGLE shared tail for EVERY cache-sourced GLIMPSE content-return path
    (the bare-root, slice-group, Lightning Rod render_tags/render_search, and
    render_symbols originators). They differ ONLY in how they obtain
    ``final_subtree``; from here on the rendering, timestamp sort, output_file
    write, and payload shape are identical, so they live here once.

    SPEC-DRIVEN (the primary-key invariant). Every RENDER-REQUEST KNOB --
    ``as_markdown`` (output format), ``sort_by``/``sort_direction``, ``since``,
    ``headings_only``, and the resolved projection ``root_uuid`` -- is read from
    the ONE opaque ``spec`` (a :class:`RenderProjectionSpec`), NEVER from
    scattered scalar params. The originating surface call is the SOLE place
    scalars exist; it mints the spec via
    ``RenderProjectionSpec.normalize_from_glimpse_args`` and that opaque object
    flows through the pipeline unchanged. ``suppress_metadata`` is DERIVED here
    (``= bool(spec.as_markdown)``), never passed -- a derived column is not part
    of the primary key.

    The remaining parameters are deliberately NOT spec fields (they are the
    materialized operands / derived facts the render OPERATES ON, not request
    identity):
      * ``final_subtree`` -- the projected tree (= project(spec, cache)).
      * ``cache_by_id``   -- the loaded /nodes-export resource.
      * ``output_file``   -- an I/O sink (Markdown disk write).
      * ``source_meta``   -- the already-assembled result-payload dict the
        caller merges in (at minimum ``_source``; slice-group adds
        ``group_id``/``group_name``/``warnings``; every content-return path adds
        the server-authoritative ``render_scope`` echo).
      * ``since_pivot_ts`` / ``since_form`` -- the curated high-water-mark, a
        POST-projection DERIVED FACT (computed upstream from the slice group's
        tag set + cache); kept out of the spec by invariant.

    This helper intentionally knows NOTHING about slice-group config or
    root_uuid resolution -- it renders a final subtree and nothing more, which
    keeps the source-projection boundary clean (per the audited design).
    """
    client = get_client()

    # Read every RENDER-REQUEST KNOB off the ONE opaque spec. The originating
    # surface already normalized these into the spec; we NEVER re-accept or
    # re-derive them as scalars here.
    as_markdown = bool(spec.as_markdown)
    # suppress_metadata is a DERIVED column (== bool(as_markdown)); it is not a
    # primary-key field, so it is computed here, never passed in.
    suppress_metadata = bool(spec.as_markdown)
    headings_only = bool(spec.headings_only)
    since = spec.since or None
    root_uuid = spec.root_uuid or ""
    # sort_by_internal() is the ONE wire('none')<->internal(None) translation;
    # sort_direction is already normalized on the spec.
    _sort_by = spec.sort_by_internal()
    _sort_dir = spec.sort_direction if spec.sort_direction in ("asc", "desc") else "asc"

    preview_nodes: list[dict[str, Any]] = [final_subtree]

    def _node_count(node: dict[str, Any]) -> int:
        n = 1
        for ch in node.get("children") or []:
            if isinstance(ch, dict):
                n += _node_count(ch)
        return n

    def _depth(node: dict[str, Any], d: int = 1) -> int:
        kids = [c for c in (node.get("children") or []) if isinstance(c, dict)]
        return d if not kids else max(_depth(c, d + 1) for c in kids)

    node_count = _node_count(final_subtree)
    depth = _depth(final_subtree)

    # TIMESTAMP SORT is a property of the TREE, not the output format, so it
    # runs ONCE here for BOTH markdown mode and full/UUID mode (previously it
    # only ran in the markdown branch, silently ignoring sort_by in full mode
    # -- fixed). _reorder_tree_by_timestamp joins createdAt/modifiedAt from the
    # cache by UUID and re-emits straddled ancestors; the full-mode
    # preview-tree renderer consumes the reordered tree just fine (each leaf
    # keeps its full ancestor path).
    _sorted_nodes = preview_nodes
    if _sort_by in ("created", "modified"):
        _reordered = client._reorder_tree_by_timestamp(
            preview_nodes,
            sort_by=_sort_by,
            direction=_sort_dir,
            cache_by_id=cache_by_id,
        )
        if _reordered:
            _sorted_nodes = _reordered

    # `since` RECENT-TAIL / CURATION-CURSOR / ITEM-COUNT filter -- applied LAST
    # (Dan), on the ALREADY-FINAL, ALREADY-SORTED forest, so it filters exactly
    # the branches the sort produced. DELEGATED WHOLLY to the ONE shared
    # orchestrator apply_since_to_forest (glimpse_since_policy): it classifies
    # the token's form (item_count 'last N' | window | curated), enforces the
    # per-form sort requirement (item-count needs NO sort; window/curated do --
    # guarded upstream, re-checked there), computes the window pivot itself, and
    # takes the curated pivot as an INJECTED arg (this cache tail is the ONE
    # caller that can compute it, from the slice group's tag set upstream --
    # since_pivot_ts, forwarded as curated_pivot_ts). One call replaces the
    # former hand-rolled window/curated branch here (and adds item-count for
    # free). `since_applied` is the orchestrator's honest echo (form + pivot/
    # count, with a note when a pivot was unresolvable).
    #
    # NOTE the since_form/since_pivot_ts params are still accepted for the
    # curated caller: since_form is now advisory (the orchestrator re-derives
    # the form from the token), and since_pivot_ts is the curated pivot we inject.
    _since_applied: dict[str, Any] | None = None
    if since is not None and str(since).strip():
        _sorted_nodes, _since_applied, _since_err = _apply_since_to_forest(
            _sorted_nodes,
            since_token=since,
            sort_by=_sort_by,
            direction=_sort_dir,
            cache_by_id=cache_by_id,
            curated_pivot_ts=since_pivot_ts,
        )
        if _since_err:
            # Malformed token / needs-a-sort. Callers guard the common cases
            # upstream, but fail loudly here too rather than silently no-op.
            err_payload: dict[str, Any] = {"success": False, "error": _since_err}
            err_payload.update(source_meta)
            return err_payload
        if _sorted_nodes is None:
            _sorted_nodes = []
        node_count = sum(_node_count(n) for n in _sorted_nodes) if _sorted_nodes else 0
        depth = max((_depth(n) for n in _sorted_nodes), default=0)

    # EMPTY-WINDOW short-circuit: a `since` prune can legitimately leave nothing
    # (no branch is newer than the pivot). The composer expects a non-empty
    # forest, so return a clean, explicit "nothing in the window" payload rather
    # than call it with []. This is a SUCCESS (an empty tail is a valid answer,
    # esp. for the curation cursor once everything recent has been curated).
    if _since_applied is not None and not _sorted_nodes:
        empty_payload: dict[str, Any] = {
            "success": True,
            "node_count": 0,
            "depth": 0,
            "since_applied": _since_applied,
            "empty_window": True,
        }
        empty_payload.update(source_meta)
        if as_markdown:
            empty_payload["preview_markdown"] = ""
        else:
            empty_payload["preview_tree"] = []
        # An empty since-window has no rows either -- emit [] explicitly so the
        # caller/client clears the top-half list rather than reading a missing
        # key (consistency with the main payload's rows block below).
        empty_payload["rows"] = []
        return empty_payload

    # Render through the SAME composer / preview-tree renderer the live-DOM
    # GLIMPSE uses, so cache-sourced output is structurally identical.
    # headings_only (titles-only) is honored in BOTH modes: it drops note
    # bodies in markdown mode and the inline [note] suffix in full mode.
    # FOCUS (Feature 2 -- 'GLIMPSE what the modal is showing right now'): when
    # the spec carries a row focus, the agent wants EXACTLY the docked modal's
    # per-row option-Y view (modal-root->N breadcrumb + N's full subtree), not
    # the whole document. We resolve the canonical {uuid, ancestor_path,
    # occurrence} triple to its occurrence-exact list-rooted index_path against
    # the SAME FINAL (sorted + since-pruned) forest, then MINT a canonical row
    # focus (_mat_focus, below) and hand it to the ONE shared materializer
    # (materialize_from_document_forest) -- byte-identical to how
    # _render_slice_row_view drives the dock's per-row render. The materializer
    # produces the NOTE-PRESERVING option-Y render_forest + a render-forest-
    # keyed RenderPolicy; BOTH output modes then consume that ONE result (the
    # FOCUS-AGNOSTIC markdown composer via render_policy; the full/UUID
    # serializer via the same policy's breadcrumb cause). The local
    # _focus_leaf/_focus_path/_focus_index_path here are purely the
    # intermediates that build _mat_focus. A None / unresolvable / non-row
    # focus leaves _mat_focus None -> the materializer renders the whole
    # document (fail-safe path below is now exact-or-error for a REQUESTED
    # focus; see the STEP-12b flip note). (Phase 0.5 Step 12b sub-commit 3b:
    # the legacy composer focus_* params + _prune_forest_to_focus_index_path
    # this comment used to describe are GONE; focus is materializer-owned.)
    #
    # PHASE 0.5 STEP 12b sub-commit 3 (ap:S12BREMAIN) -- EXACT-OR-ERROR FLIP
    # (Dan-signed-off, §5-Correction#3 / §9). A REQUESTED canonical row focus
    # (mode='row', non-empty uuid, NOT a root-click) that FAILS to resolve
    # occurrence-exactly against THIS final forest now FAILS LOUD -- a stale
    # error the caller surfaces as 'refresh the nodes cache / re-apply' -- NOT
    # a silent degrade to the whole document. The old lenient degrade showed
    # the agent content it did NOT intend, invisibly, burning tokens on the
    # wrong render. A None / malformed / ABSENT focus, and a ROOT-CLICK focus,
    # still render the whole document (that is the §9 focus-None / root path,
    # unchanged).
    _focus = spec.focus if isinstance(spec.focus, dict) else None
    _focus_leaf: str | None = None
    _focus_path: list[str] | None = None
    _focus_index_path: list[int] | None = None
    _focus_unresolved: str | None = None
    # PHASE 1 MULTI-SELECT (ap:MULTISEL): a mode='rows' focus is NOT resolved
    # by the single-triple machinery below -- it is handed VERBATIM to the
    # materializer, which owns the minimal-covering-subtree projection AND the
    # all-or-nothing exact-or-error resolution (a FocusResolutionError raised
    # there is translated to the same stale `focus_unresolved` payload the
    # single-row path emits, via the try/except around the two materializer
    # calls in the render branches below). _mat_focus_multi carries the
    # canonical rows-focus dict when present; the single-row machinery stays
    # byte-for-byte unchanged for mode='row'.
    _mat_focus_multi: dict[str, Any] | None = (
        _focus if (_focus and str(_focus.get("mode") or "") == "rows") else None
    )
    if _focus and str(_focus.get("mode") or "") == "row":
        _f_uuid = str(_focus.get("uuid") or "")
        _f_anc = [str(p) for p in (_focus.get("ancestor_path") or []) if p]
        try:
            _f_occ = int(_focus.get("occurrence") or 0)
        except (TypeError, ValueError):
            _f_occ = 0
        # The composer's focus_path must be root-first starting AT a top-level
        # node of the forest. Only meaningful for a single-rooted forest (the
        # normal slice/root GLIMPSE); if since-pruning left multiple tops we
        # focus within whichever top the triple resolves under.
        if _f_uuid:
            _top_ids = {
                str(n.get("id") or n.get("uuid") or "")
                for n in _sorted_nodes if isinstance(n, dict)
            }
            _is_root_click = _f_uuid in _top_ids and not _f_anc
            if not _is_root_click:
                _chain = list(_f_anc) + [_f_uuid]
                _resolved_ip = None
                if _chain and _chain[0] in _top_ids:
                    _resolved_ip = client._resolve_focus_index_path(
                        _sorted_nodes,
                        uuid=_f_uuid,
                        ancestor_path=_f_anc,
                        occurrence=_f_occ,
                    )
                if _resolved_ip is not None and client._node_uuid_at_index_path(
                    _sorted_nodes, _resolved_ip
                ) == _f_uuid:
                    _focus_leaf = _f_uuid
                    _focus_path = _chain
                    _focus_index_path = _resolved_ip
                else:
                    # EXACT-OR-ERROR: a real, requested, non-root focus that
                    # cannot be resolved occurrence-exactly against THIS forest.
                    # Do NOT widen to whole-document -- fail loud.
                    _focus_unresolved = _f_uuid

    # PHASE 1 MULTI-SELECT exact-or-error PRE-CHECK (ap:MULTISEL). Validate
    # EVERY selected row against the SAME final forest the materializer will
    # render, ALL-OR-NOTHING: if ANY row fails to resolve occurrence-exactly we
    # set _focus_unresolved so the SHARED stale-payload path below fires (never
    # silently drop a row, never degrade to whole-document -- §9). A row that
    # is a ROOT-CLICK (top-level uuid, empty ancestor_path) is allowed (it
    # contributes its whole top subtree, exactly as the materializer treats a
    # length-1 index_path). This mirrors the single-row EXACT-OR-ERROR flip and
    # keeps the render branches free of a FocusResolutionError try/except (the
    # materializer will succeed by construction once every row is validated
    # here).
    if _mat_focus_multi is not None and _focus_unresolved is None:
        _top_ids_m = {
            str(n.get("id") or n.get("uuid") or "")
            for n in _sorted_nodes if isinstance(n, dict)
        }
        for _mrow in (_mat_focus_multi.get("rows") or []):
            _mu = str(_mrow.get("uuid") or "")
            _manc = [str(p) for p in (_mrow.get("ancestor_path") or []) if p]
            try:
                _mocc = int(_mrow.get("occurrence") or 0)
            except (TypeError, ValueError):
                _mocc = 0
            if not _mu:
                _focus_unresolved = _mu
                break
            # Root-click element: whole top subtree; valid without a deeper
            # resolve as long as it names a real top-level node.
            if _mu in _top_ids_m and not _manc:
                continue
            _chain_m = _manc + [_mu]
            _rip = None
            if _chain_m and _chain_m[0] in _top_ids_m:
                _rip = client._resolve_focus_index_path(
                    _sorted_nodes,
                    uuid=_mu,
                    ancestor_path=_manc,
                    occurrence=_mocc,
                )
            if _rip is None or client._node_uuid_at_index_path(
                _sorted_nodes, _rip
            ) != _mu:
                _focus_unresolved = _mu
                break

    if _focus_unresolved is not None:
        stale_payload: dict[str, Any] = {
            "success": True,
            "focus_unresolved": _focus_unresolved,
            "node_count": 0,
            "depth": 0,
            "error": (
                "The requested focus row could not be resolved"
                " occurrence-exactly against the current render tree, so it"
                " will not be guessed. Refresh the nodes cache and retry"
                " (re-apply the slice if you edited Workflowy)."
            ),
        }
        stale_payload.update(source_meta)
        if as_markdown:
            stale_payload["preview_markdown"] = ""
        else:
            stale_payload["preview_tree"] = []
        stale_payload["rows"] = []
        return stale_payload

    # FOCUSED node_count / depth (the docked-modal per-row fix). node_count /
    # depth were computed above over the WHOLE scope (final_subtree / the
    # sorted-and-since-pruned forest). But when a row FOCUS resolved, BOTH
    # render modes emit only the option-Y focused view, so the whole-scope
    # stats would MISDESCRIBE what was actually returned. The FOCUSED
    # node_count / depth are therefore recomputed from the materializer's
    # render_forest INSIDE each render branch below (Steps 6/7:
    # ``_mrd.node_count`` / ``_mrd.depth`` in markdown mode, ``_mrd_full`` in
    # full/UUID mode) -- the ONE authority for 'what the focused view
    # contains', so the stats can never disagree with the render. (Phase 0.5
    # Step 12a removed the dead pre-materializer prune here: it recomputed the
    # stats via _prune_forest_to_focus_index_path only to have BOTH branches
    # immediately overwrite them from the materializer, and its _focused_forest
    # local was never read -- a true no-op post-Step-7.) A None/unresolved
    # focus leaves the whole-scope stats untouched -- byte-for-byte prior
    # behavior.

    # CANONICAL FOCUS (Phase 0.5 Steps 6/7) -- minted ONCE here, consumed by
    # BOTH render branches. We build it ONLY when the resolution block above
    # produced a resolved, round-trip-checked _focus_index_path (a real,
    # occurrence-exact, non-root focus); a None / root-click / unresolvable
    # focus leaves it None so the materializer renders the whole document
    # (preserving THIS path's degrade-to-whole-document behavior byte-for-byte
    # -- the exact-or-error flip for the cache tail is a later, separately-
    # locked step). Hoisted above the as_markdown split (Step 7) so the
    # FULL/UUID branch materializes through the SAME core the markdown branch
    # does -- one occurrence-exact source of truth, notes never blanked.
    _mat_focus: dict[str, Any] | None = None
    if _focus_index_path is not None and _focus_leaf:
        _mat_focus = {
            "mode": "row",
            "uuid": _focus_leaf,
            # ancestor_path is the focus chain minus the leaf (root-first).
            "ancestor_path": (_focus_path or [])[:-1] if _focus_path else [],
            "occurrence": 0,
        }
        # Occurrence carry-through: the resolution block matched on _f_occ;
        # recompute the canonical focus with that occurrence so the
        # materializer resolves to the SAME node (_focus_index_path already
        # encodes the exact node, so a mismatch is impossible -- identical
        # resolver over the identical forest).
        try:
            _mat_focus["occurrence"] = int(_f_occ)
        except (TypeError, ValueError, NameError):
            _mat_focus["occurrence"] = 0

    preview_tree = None
    preview_markdown = None
    if as_markdown:
        # Root regime seed (zoom-proof). The root here is fully resolvable in
        # the cache, so the seed is exact.
        _root_seed = False
        try:
            _root_seed = client._root_in_non_md_file_from_cache(
                root_uuid, cache_by_id
            )
        except Exception:
            _root_seed = False
        # PHASE 0.5 STEP 6 (ap:EXECLDG) -- the MARKDOWN cache-tail branch now
        # routes through the shared materializer core instead of threading the
        # loose focus_* / body_suppressed_ids side channels into the composer.
        # The materializer produces:
        #   * render_forest -- the note-PRESERVING option-Y tree (breadcrumb +
        #     focused subtree), or the whole forest when there is no focus, and
        #   * policy_by_occurrence -- the render-forest-keyed RenderPolicy
        #     carrying the rebase baseline (hazard-b immune, computed from the
        #     unpruned document) AND the two body-suppression causes
        #     (breadcrumb = occurrence/index-path keyed; deprecated = uuid
        #     keyed).
        # The composer then consumes render_forest + render_policy with NO
        # focus_* params and NO body_suppressed_ids -- breadcrumb + deprecated
        # body suppression come purely from the policy (B-full: a clean
        # switchover on this path; the legacy composer focus machinery stays
        # intact for the not-yet-migrated resolvers #2/#3/#4).
        #
        # FOCUS CONTRACT: _mat_focus is minted ONCE above the as_markdown split
        # (real, occurrence-exact, non-root focus only; None otherwise -> the
        # materializer renders the whole document, preserving this path's
        # degrade-to-whole-document behavior byte-for-byte).
        _mrd = client.materialize_from_document_forest(
            _sorted_nodes,
            # PHASE 1 MULTI-SELECT: a mode='rows' focus (already exact-or-error
            # pre-validated above) takes precedence; else the single-row
            # _mat_focus; else None (whole document).
            focus=(_mat_focus_multi if _mat_focus_multi is not None else _mat_focus),
            deprecated_ids=(
                set(body_suppressed_ids) if body_suppressed_ids else None
            ),
        )
        # Focused stats come from the materialized render_forest (single
        # authority), matching what is actually rendered.
        if _mat_focus is not None or _mat_focus_multi is not None:
            node_count = _mrd.node_count
            depth = _mrd.depth
        preview_markdown = client._build_markdown_preview_from_tree(
            _mrd.render_forest,
            suppress_metadata=suppress_metadata,
            root_in_non_md_file=_root_seed,
            headings_only=headings_only,
            # B-full: NO focus_* params and NO body_suppressed_ids on the
            # materialized path -- suppression + rebase are policy-driven.
            render_policy=_mrd.policy_by_occurrence,
        )
    else:
        # FULL / UUID mode (Phase 0.5 Step 7 -- POLICY-AWARE, materializer-
        # driven). FOCUS support (the motivating use case: view a clicked modal
        # row, then re-call in full+headings_only to harvest the UUIDs of
        # exactly those nodes to tag/edit).
        #
        # PRE-STEP-7 (the v3.1 ① hazard-a CRACK this fixes): the old path
        # pruned via _prune_forest_to_focus_index_path -- which BLANKS every
        # breadcrumb ancestor's note (out['note']='') -- THEN built the
        # abs-path map over that note-blanked forest. So a focused full/UUID
        # GLIMPSE LOST the breadcrumb FILE node's `→abs:` leader (the abs map
        # came back empty: no Path:/Root: header left to resolve), AND the
        # breadcrumb [note] suppression was merely the SIDE EFFECT of that
        # blanking -- both the outlawed tree-mutation and the suppression
        # mechanism in one.
        #
        # STEP 7 (materializer-driven, notes PRESERVED): route through the SAME
        # shared materializer core the markdown branch uses. It yields:
        #   * render_forest -- the note-PRESERVING option-Y tree (breadcrumb +
        #     focused subtree), or the whole forest when there is no focus; and
        #   * policy_by_occurrence -- the render-forest OCCURRENCE-keyed
        #     breadcrumb body-suppression set (v3.3 #1: keyed by index_path,
        #     NOT bare uuid, so a repeated ancestor under a sort is suppressed
        #     only at its breadcrumb occurrence).
        # The abs-path map is now built over the NOTE-PRESERVING render_forest,
        # so the breadcrumb file node's `→abs:` leader SURVIVES (the hazard-a
        # fix -- flips the Step-1 baseline lock, with sign-off). The serializer
        # withholds each breadcrumb occurrence's inline [note] via the policy
        # (include_deprecated=False inside the serializer -> DEPBOD stays
        # Markdown-only, v3.1 ② / v3.2(a)). A None / root-click / unresolvable
        # focus leaves _mat_focus None -> whole document, byte-for-byte as
        # before this materialized path existed.
        _mrd_full = client.materialize_from_document_forest(
            _sorted_nodes,
            # PHASE 1 MULTI-SELECT: rows-focus (pre-validated) wins, else the
            # single-row _mat_focus, else None.
            focus=(_mat_focus_multi if _mat_focus_multi is not None else _mat_focus),
            deprecated_ids=None,  # full/UUID never honors DEPBOD (v3.1 ②)
        )
        if _mat_focus is not None or _mat_focus_multi is not None:
            node_count = _mrd_full.node_count
            depth = _mrd_full.depth
        _full_nodes = _mrd_full.render_forest
        # abs-map over the NOTE-PRESERVING render_forest (hazard-a fix).
        abs_path_by_uuid = client._build_abs_path_map_for_preview(_full_nodes)
        preview_tree = client._annotate_preview_ids_and_build_tree(
            _full_nodes, "WG", abs_path_by_uuid=abs_path_by_uuid,
            headings_only=headings_only,
            render_policy=_mrd_full.policy_by_occurrence,
        )

    # Optional disk write, mirroring the DOM GLIMPSE output_file contract for
    # the markdown case (single compact .md). Full-mode disk export of a cache
    # subtree is out of scope here (callers guard it loudly); we still return
    # the in-memory preview either way.
    if output_file is not None and as_markdown and isinstance(preview_markdown, str):
        try:
            with open(output_file, "w", encoding="utf-8") as f:
                f.write(preview_markdown)
                if preview_markdown and not preview_markdown.endswith("\n"):
                    f.write("\n")
        except Exception as e:  # noqa: BLE001
            return {"success": False, "error": f"Failed to write output_file: {e}"}
        written: dict[str, Any] = {
            "success": True,
            "node_count": node_count,
            "depth": depth,
            "output_file": output_file,
            "bytes_written": len(preview_markdown.encode("utf-8")),
        }
        written.update(source_meta)
        if _since_applied is not None:
            written["since_applied"] = _since_applied
        return written

    payload: dict[str, Any] = {
        "success": True,
        "node_count": node_count,
        "depth": depth,
    }
    payload.update(source_meta)
    if _since_applied is not None:
        payload["since_applied"] = _since_applied
    if preview_markdown is not None:
        payload["preview_markdown"] = preview_markdown
    else:
        payload["preview_tree"] = preview_tree
    # ROWS from the SAME final (sorted + since-pruned) forest the composer
    # rendered, so the caller's top-half tree-view list can never disagree with
    # the bottom render on occurrence order (the Scoped Lightning Rod uses
    # these instead of rebuilding rows from a pre-sort forest). Built via the
    # ONE row-identity authority (_build_modal_rows -> _iter_markdown_focus_
    # rows), so occurrence indices match what the render produced. focus=None
    # on the Scoped path, so this is the whole re-rooted document's rows.
    try:
        _out_rows: list[dict[str, Any]] = []
        for _fr in (_sorted_nodes or []):
            if isinstance(_fr, dict):
                _out_rows.extend(client._build_modal_rows(_fr) or [])
        payload["rows"] = _out_rows
    except Exception:
        payload["rows"] = []
    return payload


# @beacon[
#   id=slice-groups@_glimpse_root_uuid_from_cache,
#   role=async _glimpse_root_uuid_from_cache(root_uuid, as_markdown, output_file, sort_by, sort_direction),
#   slice_labels=f8-expand,nexus--glimpse-extension,nexus--md-preview,core-v1-keep,
#   kind=ast,
#   comment=RAW-DUMP server-side GLIMPSE by BARE root_uuid -- the thin wrapper. NO WebSocket at all (not even the tab-agnostic slice-group config read): it needs only the /nodes-export cache. Resolves root_uuid prefix-tolerantly via the SHARED _resolve_uuid_with_prefix_fallback (exact hit -> adopt; unique prefix -> adopt silently; multi -> did-you-mean disambiguation; none -> cache-miss error), projects the COMPLETE subtree via build_slice_subtree_from_cache(..., member_all=True) (every descendant is a member; no slice filtering; NO Phase 2/3 expand/suppress/deprecated), then hands off to the SHARED _render_cache_subtree_glimpse tail. This is the pure SCRY-as-Markdown capability: GLIMPSE everything under any UUID server-side, no live Workflowy expansion state required. _source=cache_root_uuid.
# ]
async def _glimpse_root_uuid_from_cache(
    *,
    root_uuid: str,
    as_markdown: bool,
    output_file: str | None,
    sort_by: str | None,
    sort_direction: str,
    headings_only: bool = False,
    since: str | None = None,
    boundary_predicate=None,
    focus: dict[str, Any] | None = None,
) -> dict:
    """RAW-DUMP GLIMPSE of an entire cache subtree by bare ``root_uuid``.

    The pure "SCRY-as-Markdown" path: given ANY Workflowy UUID, project the
    COMPLETE subtree beneath it straight from the /nodes-export cache and
    render it through the exact same composer the live-DOM GLIMPSE uses -- with
    NO live Workflowy expansion state, and (unlike the slice-group path) NO
    WebSocket touch whatsoever. Every descendant passes unconditionally (as if
    each carried a matching, non-deprecated tag); there is no slice membership
    filter and no Phase-2/3 expand/suppress/deprecated policy -- it is a raw
    dump by design.

    ``root_uuid`` is resolved prefix-tolerantly against the cache via the
    shared ``_resolve_uuid_with_prefix_fallback`` (the same UUID-hallucination
    tolerance SCRY and the anchor tools use): an exact hit is used directly; a
    unique prefix match is adopted silently; multiple matches return a
    'did you mean?' disambiguation; no match returns an actionable cache-miss
    error.

    ``boundary_predicate`` (optional STOP-RECURSION traversal policy, default
    None): a pure ``(node) -> bool`` (typically
    :func:`f8_slice_policy.build_anchor_boundary_predicate` over the live
    anchor tags) that, when a CHILD satisfies it, makes the walk emit that
    child as a LEAF and NOT descend into its subtree (root exempt). This is the
    ``descend_policy='stop_at_child_anchors'`` behavior. The predicate is built
    by the CALLER (the ``glimpse`` tool, which owns the one config-read WS
    touch needed to read the anchor tags) and passed in here, so THIS function
    stays transport-free -- NO WebSocket, NO config read -- exactly as before.
    Default None => an ordinary raw dump (byte-for-byte prior behavior).
    """
    client = get_client()
    # Layer-1 UUID primitive (shared exact-hit + prefix kernel). NOTE: this
    # import was previously ABSENT from this function -- the old code called
    # the bare `_resolve_uuid_with_prefix_fallback` name with no import in
    # scope (the only import lived, function-locally, in the slice-group
    # resolver far below), so the prefix-fallback branch here would have
    # NameError'd on a non-exact root_uuid. Routing through the primitive with
    # a proper local import fixes that latent defect as part of the Commit-0
    # unification.
    from .client.api_client_nexus import resolve_uuid_or_anchor_point_handle

    _root = str(root_uuid or "").strip()
    if not _root:
        return {"success": False, "error": "root_uuid must be a non-empty string."}

    # `since` FORM-B GUARD: the curation cursor (since="curated") REQUIRES a
    # slice group to define "which nodes count as curated", so it is invalid on
    # a bare-root RAW DUMP (which has no slice semantics). Fail loudly. Form A
    # (a time window like "1w") is fine here and is applied in the shared tail.
    if isinstance(since, str) and since.strip().lower() == "curated":
        return {
            "success": False,
            "error": (
                "since='curated' (the new-since-last-curated cursor) requires a "
                "slice_group -- it is meaningless on a bare root_uuid GLIMPSE, "
                "which has no slice/tag membership to define 'curated'. Use "
                "slice_group=... with since='curated', or pass a time window "
                "(e.g. since='1w') here instead."
            ),
        }

    # Build the cache map (the ONLY dependency -- no WebSocket, no config read).
    try:
        all_nodes = client._get_nodes_export_cache_nodes() or []
    except Exception as e:  # noqa: BLE001
        return {
            "success": False,
            "error": (
                f"/nodes-export cache unavailable ({e}); call "
                "workflowy_refresh_nodes_export_cache and retry."
            ),
        }
    cache_by_id: dict[str, dict[str, Any]] = {
        str(n["id"]): n for n in all_nodes if isinstance(n, dict) and n.get("id")
    }

    # Prefix-tolerant resolution via the shared UUID-OR-AP-ID helper: root_uuid
    # scopes a GENERIC Workflowy node, so it accepts either a UUID (exact or
    # prefix) OR an [ap:CORE] anchor-point handle -- but NOT a source-code
    # symbol (meaningless for a raw-dump scope). UUID wins first; an ambiguous
    # UUID prefix STOPS; only a fully-unresolved UUID falls through to AP-ID.
    # Miss-POLICY (the error framing below) stays here; the helper preserves
    # the Layer-1 tri-state shape so _cache_root_resolution_error is unchanged.
    handle = resolve_uuid_or_anchor_point_handle(_root, cache_by_id)
    if handle.get("resolved_uuid"):
        resolved = str(handle["resolved_uuid"])
    else:
        # Ambiguous / missing -> the shared envelope (bare; no group fields).
        return _cache_root_resolution_error(handle, display=str(root_uuid))

    # Project the COMPLETE subtree (member_all=True -> every descendant kept).
    # NO Phase 2/3: a raw dump has no expand/suppress/deprecated semantics.
    # exclude_completed: SERVER-SIDE GLIMPSE completed-node policy (hardcoded
    # SERVER_SIDE_GLIMPSE_EXCLUDE_COMPLETED). This is a server-side (cache)
    # path, so completed subtrees are pruned at Phase-1 admit time -- even a
    # raw dump ('everything under here EXCEPT completed subtrees'). The root
    # itself is exempt by construction (see the policy block in
    # f8_slice_policy), so pointing this at a completed node still shows it.
    subtree = build_slice_subtree_from_cache(
        cache_by_id,
        resolved,
        [],
        member_all=True,
        exclude_completed=SERVER_SIDE_GLIMPSE_EXCLUDE_COMPLETED,
        # STOP-RECURSION boundary (descend_policy='stop_at_child_anchors').
        # Pre-built by the caller from the live anchor tags; None => a plain
        # raw dump. Threaded straight into the Phase-1 traversal.
        boundary_predicate=boundary_predicate,
    )
    if subtree is None:
        # Should not happen (we verified presence above), but stay fail-loud.
        return {
            "success": False,
            "error": (
                f"root_uuid {resolved!r} could not be projected from the "
                "/nodes-export cache; call workflowy_refresh_nodes_export_cache "
                "and retry."
            ),
        }

    # SERVER-AUTHORITATIVE render_scope echo (Option Y) on the raw-dump
    # CONTENT-RETURN path. Composed HERE (the caller owns its scope identity)
    # and merged by the shared tail via source_meta -- the SAME idiom the
    # Lightning Rod + slice-group content-return paths use. The tail stays
    # scope-ignorant; no scope fields are threaded through it. kind='raw_root'
    # (is_raw_dump=True, no group, root_overridden=False). descend_policy is
    # recovered from whether the caller supplied a stop-at-child-anchors
    # boundary predicate (the raw function is handed the predicate, not the
    # string). match_scope is meaningless for an unconditional raw dump, so the
    # composer default 'name_and_note' stands.
    _descend_policy = "stop_at_child_anchors" if boundary_predicate is not None else "all"
    # Phase E4: SERVER-AS-ORIGINATOR. Build ONE RenderProjectionSpec from the
    # MCP-arg surface (raw_root cell: root only, no group, no lightning), then
    # override with the RESOLVED root so render_scope echoes the RESOLVED scope
    # (invariant 4), and compose it via the E1 bridge. This is the legitimate
    # server-origin spec construction (NOT a wire re-parse) -- the content-
    # return GLIMPSE tool IS an originator of a fresh render request.
    _raw_spec = RenderProjectionSpec.normalize_from_glimpse_args(
        root_uuid=resolved,
        # FOCUS (Feature 2): when the agent passes the docked modal's currently-
        # selected row triple, the raw-dump render is the focused option-Y view
        # of that row (breadcrumb + subtree) instead of the whole subtree --
        # 'GLIMPSE what the modal is showing right now'. None => whole subtree.
        focus=focus,
        descend_policy=_descend_policy,
        sort_by=sort_by,
        sort_direction=sort_direction,
        since=str(since or ""),
        headings_only=headings_only,
        as_markdown=as_markdown,
    ).with_overrides(root_uuid=resolved)
    _raw_render_scope = _compose_render_scope_from_spec(_raw_spec)
    # ONE spec, built at this originating surface, drives BOTH the render_scope
    # echo (above) AND the shared render tail (below). No render-request scalar
    # crosses into the tail -- the opaque spec carries them all.
    return _render_cache_subtree_glimpse(
        spec=_raw_spec,
        final_subtree=subtree,
        cache_by_id=cache_by_id,
        output_file=output_file,
        source_meta={
            "_source": "cache_root_uuid",
            "root_uuid": resolved,
            "render_scope": _raw_render_scope,
        },
    )


# @beacon[
#   id=lightning-rod@_lightning_rod_render_symbols,
#   slice_labels=f8-expand,nexus--glimpse-extension,nexus--md-preview,core-v1-keep,
#   kind=ast,
#   comment=DYNAMIC TAG-FREE BEACON SLICE (Lightning Rod mode='render_symbols'). Resolves a mixed list of UUIDs and/or symbols (function/class/beacon names) per-item, UUID-first then symbol-fallback (favor flag), scopes to REQUIRED root_uuids (single or list), applies ABSOLUTE global-suppression filtering (option B) then buckets survivors resolved(1)/ambiguous(N)/unresolved(0)/out-of-scope. Builds the render from the resolved set + LCA connective root via build_selected_subtree_from_cache and the SHARED _render_cache_subtree_glimpse tail (Phase-1 SELECTION only; no Phase 2/3/4). Markdown-only (no bracketed mode). Non-fatal: problem items are reported BOTH in-band (appended '## WARNING Unresolved/ambiguous symbols' section) AND out-of-band (resolution_report + warning). ONE WebSocket touch (unlike other Lightning Rod modes): the tab-agnostic get_slice_group_config read to obtain f8_global_never_expand_tags (the wfy-suppress list). Resolution uses ONLY the two shared resolvers (resolve_uuid_like_node_handle + client.read_uuid_from_symbol) -- no bespoke resolution logic. Where the symbol list comes from: a phase-1 architect agent that read a larger slice and passes forward exactly the symbols/UUIDs the phase-2 session should see. | SHARED render-symbols projection core (the anti-seam extraction). The SINGLE resolve->scope->suppress->bucket->LCA implementation, called by BOTH the MCP-return path (_lightning_rod_render_symbols) AND the docked-modal push cell (_handle_render_slice_modal's render_symbols branch), so the two can NEVER drift on resolution semantics. PURE of transport: it takes an already-loaded cache_by_id + an already-resolved suppress_tags list (each caller reads those in its own way -- the MCP path via _resolve_slice_group_config(None), the modal path via its own nested get_slice_group_config read) and returns {ok, error?, lca_root, resolved_ids, resolution_report, report_markdown, warning}. Uses ONLY the two shared resolvers (resolve_uuid_like_node_handle + client.read_uuid_from_symbol) -- no bespoke resolution logic -- and the shared _symbol_report_row for rich ambiguity rows. No render, no WebSocket, no disk here; the callers own the render tail + reporting placement.,
# ]
async def _project_render_symbols_from_cache(
    *,
    cache_by_id: "dict[str, dict]",
    symbols: "list[str]",
    resolved_roots: "list[str]",
    suppress_tags: "list[str]",
    favor: str = "uuid",
) -> dict:
    """Resolve/scope/suppress/bucket a render_symbols request; compute the LCA.

    The shared core both render_symbols consumers call. ``cache_by_id`` and
    ``suppress_tags`` are supplied by the caller (each reads them via its own
    transport), keeping this function pure of WebSocket/disk concerns while the
    RESOLUTION semantics stay byte-identical across the MCP-return and
    docked-modal paths. ``resolved_roots`` must already be prefix-resolved and
    de-duped by the caller.

    Returns a dict:
      * ``{"ok": False, "error": str}`` -- disjoint roots (no LCA).
      * ``{"ok": True, "lca_root", "resolved_ids" (set), "resolution_report",
            "report_markdown", "warning"}`` -- otherwise (``resolved_ids`` may
            be empty; the caller decides how to render an empty selection).
    """
    from .client.api_client_nexus import resolve_uuid_like_node_handle

    client = get_client()
    _symbols = list(symbols or [])

    # ---- Per-item resolution -> scope -> suppression -> bucket -----------
    resolved_ids: set[str] = set()          # clean single matches (the slice)
    ambiguous_items: list[dict] = []        # >1 survivor after scope+suppress
    unresolved_items: list[dict] = []       # 0 raw candidates
    out_of_scope_items: list[dict] = []     # had candidates, none in scope
    all_suppressed_items: list[dict] = []   # in-scope candidates, all suppressed

    # RICH candidate descriptors, keyed by uuid, accumulated across items so the
    # ambiguity report reuses the SAME {uuid,name,file_path,ast_qualname,line,
    # via} rows the ONE symbol resolver already produced (via
    # read_uuid_from_symbol -> read_text_snippet_by_symbol's shared
    # _build_candidate_descriptor). This is what kills the 5th ambiguity
    # dialect: we DON'T rebuild a poorer row -- we carry the resolver's own.
    # A UUID-path candidate (from resolve_uuid_like_node_handle) has no path in
    # its descriptor, so we best-effort ENRICH it below via
    # resolve_cartographer_path_from_node (the existing Root:/Path: ancestor
    # walk), tolerating the 'no resolvable path' case.
    descriptors_by_uuid: dict[str, dict] = {}

    def _remember(desc: dict) -> None:
        uid = str(desc.get("uuid") or "")
        if uid and uid not in descriptors_by_uuid:
            descriptors_by_uuid[uid] = desc

    def _uuid_shaped(s: str) -> bool:
        # A dashed-UUID shape (or a bare hex run) -- cheap structural test so we
        # know whether to try the UUID resolver first. The resolver itself is
        # the authority; this only decides ordering per the `favor` flag.
        t = s.replace("-", "")
        return len(t) >= 8 and all(c in "0123456789abcdefABCDEF" for c in t)

    _favor = str(favor or "uuid").strip().lower()
    for item in _symbols:
        raw_candidate_ids: list[str] = []

        # 1) RESOLVE -- UUID-first (default) then symbol-fallback, or the
        #    reverse when favor='symbol'. UUID resolution is a pure cache hit;
        #    symbol resolution runs the shared read_uuid_from_symbol pipeline.
        #    Both paths REMEMBER the rich descriptor for later report rows.
        try_uuid_first = (_favor == "uuid")
        looks_uuid = _uuid_shaped(item)

        async def _try_symbol() -> list[str]:
            try:
                res = await client.read_uuid_from_symbol(
                    file_path=None, symbol=item, symbol_kind="auto"
                )
            except Exception:  # noqa: BLE001
                return []
            ids: list[str] = []
            for c in (res.get("candidates") or []):
                if isinstance(c, dict) and c.get("uuid"):
                    _remember(c)  # rich: uuid/name/file_path/ast_qualname/line/via
                    ids.append(str(c["uuid"]))
            return ids

        def _try_uuid() -> list[str]:
            h = resolve_uuid_like_node_handle(item, cache_by_id)
            if h.get("resolved_uuid"):
                uid = str(h["resolved_uuid"])
                _remember({"uuid": uid, "name": None})  # enriched below
                return [uid]
            # An ambiguous UUID-PREFIX yields candidates; carry them forward so
            # scope/suppression can still disambiguate.
            ids: list[str] = []
            for c in (h.get("candidates") or []):
                if isinstance(c, dict) and c.get("uuid"):
                    _remember({"uuid": str(c["uuid"]), "name": c.get("name")})
                    ids.append(str(c["uuid"]))
            return ids

        if try_uuid_first and looks_uuid:
            raw_candidate_ids = _try_uuid()
            if not raw_candidate_ids:
                raw_candidate_ids = await _try_symbol()
        else:
            # favor='symbol', or the item is not UUID-shaped: symbol first.
            raw_candidate_ids = await _try_symbol()
            if not raw_candidate_ids and looks_uuid:
                raw_candidate_ids = _try_uuid()

        raw_candidate_ids = list(dict.fromkeys(raw_candidate_ids))
        if not raw_candidate_ids:
            unresolved_items.append({"item": item, "candidates": []})
            continue

        # 2) SCOPE FILTER -- keep only candidates under at least one passed root.
        in_scope = [
            cid for cid in raw_candidate_ids
            if is_descendant_of_any_root(cache_by_id, cid, resolved_roots)
        ]
        if not in_scope:
            out_of_scope_items.append({
                "item": item,
                "candidates": [_symbol_report_row(cache_by_id, cid, descriptors_by_uuid) for cid in raw_candidate_ids],
            })
            continue

        # 3) SUPPRESSION FILTER (ABSOLUTE) -- drop candidates under a wfy-suppress
        #    ancestor. A suppressed subtree must never render, so this is
        #    unconditional, not a mere tie-breaker.
        survivors = [
            cid for cid in in_scope
            if not node_has_suppress_ancestor(cache_by_id, cid, suppress_tags)
        ]

        # 4) BUCKET the survivors.
        if len(survivors) == 1:
            resolved_ids.add(survivors[0])
        elif len(survivors) > 1:
            ambiguous_items.append({
                "item": item,
                "candidates": [_symbol_report_row(cache_by_id, cid, descriptors_by_uuid) for cid in survivors],
            })
        else:
            # In scope but every candidate was suppressed.
            all_suppressed_items.append({
                "item": item,
                "candidates": [_symbol_report_row(cache_by_id, cid, descriptors_by_uuid) for cid in in_scope],
            })

    # ---- Connective root = LCA of the passed roots -----------------------
    # (single root -> itself). The actual membership is the resolved-id
    # predicate, so the LCA only supplies the connective spine (a wider LCA
    # never widens what renders).
    lca_root = compute_lca_from_cache(cache_by_id, resolved_roots)
    if lca_root is None:
        return {
            "ok": False,
            "error": (
                "The supplied root_uuids share no common ancestor in the cache "
                "(disjoint trees); cannot compute a connective render root. "
                "Pass roots within one tree, or call render_symbols once per "
                "tree."
            ),
        }

    resolution_report = {
        "resolved": sorted(resolved_ids),
        "resolved_count": len(resolved_ids),
        "ambiguous": ambiguous_items,
        "unresolved": unresolved_items,
        "out_of_scope": out_of_scope_items,
        "all_suppressed": all_suppressed_items,
        "roots": resolved_roots,
        "lca_root": lca_root,
    }
    _problem_count = (
        len(ambiguous_items) + len(unresolved_items)
        + len(out_of_scope_items) + len(all_suppressed_items)
    )
    warning = None
    if _problem_count:
        warning = (
            f"{_problem_count} of {len(_symbols)} symbol(s) did not cleanly "
            f"resolve to a single in-scope, non-suppressed node "
            f"({len(ambiguous_items)} ambiguous, {len(unresolved_items)} "
            f"unresolved, {len(out_of_scope_items)} out-of-scope, "
            f"{len(all_suppressed_items)} all-suppressed). See resolution_report "
            "and the report section at the bottom of the render."
        )

    report_markdown = _render_symbols_report_markdown(
        ambiguous_items, unresolved_items, out_of_scope_items, all_suppressed_items
    )

    return {
        "ok": True,
        "lca_root": lca_root,
        "resolved_ids": resolved_ids,
        "resolution_report": resolution_report,
        "report_markdown": report_markdown,
        "warning": warning,
    }


async def _lightning_rod_render_symbols(
    *,
    symbols: "list[str] | None",
    root_uuids: "list[str] | None",
    favor: str = "uuid",
    as_markdown: bool = True,
    output_file: str | None = None,
    sort_by: str | None = None,
    sort_direction: str = "asc",
    headings_only: bool = False,
    since: str | None = None,
) -> dict:
    """Render a dynamic, tag-free beacon slice from a list of UUIDs/symbols.

    See the beacon comment above for the full contract. In brief: resolve each
    item (UUID-first, symbol-fallback), scope-filter to ``root_uuids``, apply
    absolute global-suppression filtering, bucket the survivors, then build +
    render the resolved set through the shared cache-projection tail. Problem
    items are reported non-fatally, both in the Markdown and structurally.

    The resolve->scope->suppress->bucket->LCA core is the SHARED
    :func:`_project_render_symbols_from_cache` (also used by the docked-modal
    push cell), so the MCP-return path and the modal path can never drift on
    resolution semantics. This function owns only the cache/suppress reads, the
    render tail, and the reporting placement for the MCP-return surface.
    """
    from .client.api_client_nexus import resolve_uuid_like_node_handle

    client = get_client()

    # ---- Validate inputs -------------------------------------------------
    _symbols = [str(s).strip() for s in (symbols or []) if str(s).strip()]
    if not _symbols:
        return {
            "success": False,
            "error": (
                "render_symbols requires a non-empty `symbols` list (UUIDs "
                "and/or function/class/beacon names)."
            ),
        }
    _roots = [str(r).strip() for r in (root_uuids or []) if str(r).strip()]
    if not _roots:
        return {
            "success": False,
            "error": (
                "render_symbols requires at least one root_uuid to scope the "
                "selection (single or list). A vault-wide no-root mode is not "
                "supported in v1."
            ),
        }
    _favor = str(favor or "uuid").strip().lower()
    if _favor not in ("uuid", "symbol"):
        return {
            "success": False,
            "error": f"Unknown favor {favor!r}; use 'uuid' (default) or 'symbol'.",
        }
    # MARKDOWN-ONLY CONTRACT (v1). render_symbols composes ONE Markdown
    # pseudo-document and appends its ambiguity/unresolved report to the
    # bottom of that Markdown; the full/UUID (preview_tree) form has no place
    # for the in-band report and would give a DIFFERENT reporting behavior for
    # the same mode (a seam). Loud-reject rather than half-support it.
    if not as_markdown:
        return {
            "success": False,
            "error": (
                "render_symbols is Markdown-only in v1; pass as_markdown=True "
                "(the full/UUID preview_tree form is not supported for this "
                "mode)."
            ),
        }
    if isinstance(since, str) and since.strip().lower() == "curated":
        return {
            "success": False,
            "error": (
                "since='curated' is meaningless for render_symbols (no slice "
                "tag set defines 'curated'). Use a time window (e.g. '1w') or "
                "an item count (e.g. 'last 20')."
            ),
        }

    # ---- Load the cache --------------------------------------------------
    try:
        all_nodes = client._get_nodes_export_cache_nodes() or []
    except Exception as e:  # noqa: BLE001
        return {
            "success": False,
            "error": (
                f"/nodes-export cache unavailable ({e}); call "
                "workflowy_refresh_nodes_export_cache and retry."
            ),
        }
    cache_by_id: dict[str, dict] = {
        str(n["id"]): n for n in all_nodes if isinstance(n, dict) and n.get("id")
    }

    # ---- Resolve the passed root(s) prefix-tolerantly --------------------
    # Layer-1 UUID/AP-ID primitive. Imported LOCALLY here, exactly like every
    # other call site in this module (the name is never module-level imported).
    # This import was MISSING, so this loop NameError'd at runtime -- the
    # reproducible render_symbols failure (gather/render_tags/render_search were
    # unaffected because they never reach this function).
    from .client.api_client_nexus import resolve_uuid_or_anchor_point_handle

    resolved_roots: list[str] = []
    for r in _roots:
        h = resolve_uuid_or_anchor_point_handle(r, cache_by_id)
        if h.get("resolved_uuid"):
            resolved_roots.append(str(h["resolved_uuid"]))
        else:
            return _cache_root_resolution_error(h, display=r, label="root_uuid")
    # De-dupe while preserving order.
    resolved_roots = list(dict.fromkeys(resolved_roots))

    # ---- ONE WebSocket touch: read the global-suppression tag list -------
    # (f8_global_never_expand_tags, e.g. ['wfy-suppress']). This is the SAME
    # tab-agnostic get_slice_group_config read the slice-group tools use. It is
    # the single documented deviation from Lightning Rod's usual cache-only,
    # zero-WebSocket property -- unavoidable, since suppression lives in the
    # extension options.
    #
    # FAIL LOUD (Dan): suppression is part of RESOLUTION semantics, not a
    # cosmetic option -- if we cannot read the suppress config we cannot know
    # which candidates are eligible, so we must NOT silently render possibly-
    # suppressed content. We therefore do NOT swallow the error:
    # _resolve_slice_group_config RAISES when no Workflowy tab is reachable,
    # and we let that propagate (it becomes a normal MCP tool error via the
    # lightning_rod wrapper's except/re-raise -- no new error machinery, the
    # hard-fail rides the existing exception rail). Note the crucial
    # distinction: a reachable tab with ZERO suppress tags configured is NOT a
    # failure -- it returns an empty list, node_has_suppress_ancestor then
    # suppresses nothing, and the render proceeds normally. Only an actual
    # WebSocket/tab failure hard-errors.
    _groups, _active, _postfixes, suppress_tags, _raw = await _resolve_slice_group_config(None)

    # ---- SHARED resolve -> scope -> suppress -> bucket -> LCA -------------
    # The one core both render_symbols consumers share (also the modal push
    # cell), so resolution semantics can never drift.
    proj = await _project_render_symbols_from_cache(
        cache_by_id=cache_by_id,
        symbols=_symbols,
        resolved_roots=resolved_roots,
        suppress_tags=suppress_tags,
        favor=_favor,
    )
    if not proj.get("ok"):
        return {"success": False, "error": proj.get("error") or "render_symbols projection failed."}
    lca_root = proj["lca_root"]
    resolved_ids = proj["resolved_ids"]
    resolution_report = proj["resolution_report"]
    _report_md = proj["report_markdown"]
    warning = proj["warning"]

    # ONE spec, built at this originating surface (lightning_rod cell -- the
    # opaque `lightning` selection carries the render_symbols request verbatim),
    # overridden with the resolved LCA root. It drives BOTH the render_scope
    # echo AND the shared render tail below; no render-request scalar crosses
    # into the tail. as_markdown is always True here (as_markdown=False is
    # rejected upstream for render_symbols), but pass it explicitly so the spec
    # is truthful rather than relying on the default.
    _symbols_spec = RenderProjectionSpec.normalize_from_glimpse_args(
        lightning={
            "mode": "render_symbols",
            "symbols": _symbols,
            "root_uuids": resolved_roots,
            "favor": _favor,
            "match_scope": "name_and_note",
        },
        sort_by=sort_by,
        sort_direction=sort_direction,
        since=str(since or ""),
        headings_only=headings_only,
        as_markdown=as_markdown,
    ).with_overrides(root_uuid=lca_root)
    source_meta = {
        "_source": "lightning_rod_render_symbols",
        "root_uuids": resolved_roots,
        "mode": "render_symbols",
        "resolution_report": resolution_report,
        "render_scope": _compose_render_scope_from_spec(_symbols_spec),
    }
    if warning:
        source_meta["warning"] = warning

    # No cleanly-resolved node: return a SUCCESS with an empty render + the full
    # report, rather than an error (mirrors the empty-window contract). The
    # agent still gets the ambiguity/unresolved detail to act on.
    if not resolved_ids:
        payload = {
            "success": True,
            "node_count": 0,
            "depth": 0,
            "empty_selection": True,
        }
        payload.update(source_meta)
        if as_markdown:
            payload["preview_markdown"] = _report_md or ""
        else:
            payload["preview_tree"] = []
        return payload

    member_predicate = (lambda node: str(node.get("id")) in resolved_ids)
    # render_symbols has NO descend-boundary in v1: the selection is an
    # EXPLICIT resolved-id set scoped by root_uuids, not a descendant walk, so
    # a stop_at_child_anchors boundary is meaningless here (and is rejected
    # upstream for this mode). Bind None explicitly -- the prior reference to an
    # undefined `_boundary_predicate` was a latent NameError on the successful
    # (resolved_ids non-empty) render path.
    _boundary_predicate = None
    final_subtree = build_selected_subtree_from_cache(
        cache_by_id,
        lca_root,
        member_predicate,
        exclude_completed=SERVER_SIDE_GLIMPSE_EXCLUDE_COMPLETED,
    )
    if final_subtree is None:
        return {
            "success": False,
            "error": (
                f"LCA root {lca_root!r} could not be projected from the cache; "
                "refresh the cache and retry."
            ),
        }

    # SPEC-DRIVEN: the ONE _symbols_spec (root already overridden to the LCA)
    # carries every render-request knob. output_file is passed None here on
    # PURPOSE -- the in-band ambiguity report must be appended to the Markdown
    # BEFORE the file is written, so this caller owns its own disk write below
    # (output_file is an I/O sink, not a spec field).
    result = _render_cache_subtree_glimpse(
        spec=_symbols_spec,
        final_subtree=final_subtree,
        cache_by_id=cache_by_id,
        output_file=None,  # disk write handled below so the report is included
        source_meta=source_meta,
    )

    # ---- Append the in-band report to the Markdown (Markdown-only mode) ---
    if _report_md and isinstance(result, dict) and isinstance(result.get("preview_markdown"), str):
        result["preview_markdown"] = result["preview_markdown"].rstrip("\n") + "\n\n" + _report_md

    # ---- Optional disk write (AFTER report append, so the .md matches) ----
    if output_file is not None and as_markdown and isinstance(result, dict) \
            and isinstance(result.get("preview_markdown"), str):
        try:
            with open(output_file, "w", encoding="utf-8") as f:
                f.write(result["preview_markdown"])
                if not result["preview_markdown"].endswith("\n"):
                    f.write("\n")
            result["output_file"] = output_file
            result["bytes_written"] = len(result["preview_markdown"].encode("utf-8"))
        except Exception as e:  # noqa: BLE001
            return {"success": False, "error": f"Failed to write output_file: {e}"}

    return result


# @beacon[
#   id=lightning-rod@_symbol_report_row,
#   slice_labels=f8-expand,nexus--glimpse-extension,nexus-path-resolution-logic,core-v1-keep,
#   kind=ast,
#   comment=render-symbols ambiguity/unresolved REPORT ROW builder -- the anti-seam. It REUSES the rich descriptor the ONE symbol resolver already produced (uuid/name/file_path/ast_qualname/line/via via read_uuid_from_symbol -> _build_candidate_descriptor), looked up from descriptors_by_uuid, rather than rebuilding a poorer row (which was the 5th ambiguity dialect). For a UUID-path candidate (whose descriptor carries no path), it BEST-EFFORT enriches file_path via the EXISTING resolve_cartographer_path_from_node ancestor walk (the same Root:/Path: header logic used everywhere), and fills name from the cache -- tolerating the documented 'no resolvable path' case (a candidate under an unmapped region, or a multi-root call where a given candidate's chain has no Root:/Path: header) by leaving file_path None. Name is DOM-markup-stripped for readability. This is the closest we get to ONE ambiguity descriptor without a broader refactor of the four existing reporters (out of scope now).
# ]
def _symbol_report_row(
    cache_by_id: dict[str, dict],
    node_id: str,
    descriptors_by_uuid: dict[str, dict],
) -> dict:
    """Rich {uuid,name,file_path,ast_qualname,line,via} row for a report entry.

    Prefers the descriptor the symbol resolver already built (reuse, not
    rebuild). Best-effort enriches a missing ``name`` (from the cache) and a
    missing ``file_path`` (via :func:`resolve_cartographer_path_from_node`,
    the existing Root:/Path: ancestor walk), tolerating the case where no path
    metadata exists on the candidate's ancestor chain (``file_path`` stays
    None). Never raises.
    """
    uid = str(node_id)
    desc = dict(descriptors_by_uuid.get(uid) or {"uuid": uid})
    node = cache_by_id.get(uid) or {}

    # Name: prefer the resolver's; else the cache name. DOM-markup-stripped.
    name = desc.get("name") or node.get("name") or "(no name)"
    try:
        client = get_client()
        name = client._strip_workflowy_dom_markup_for_preview(str(name))
    except Exception:  # noqa: BLE001
        name = str(name)
    desc["name"] = name

    # file_path: prefer the resolver's; else best-effort resolve via the
    # existing Cartographer Root:/Path: ancestor walk. Tolerate no-path.
    if not desc.get("file_path"):
        try:
            from .client.api_client_nexus import resolve_cartographer_path_from_node
            resolved = resolve_cartographer_path_from_node(
                node_id=uid, nodes_by_id=cache_by_id
            )
            abs_path = (resolved or {}).get("abs_path") if isinstance(resolved, dict) else None
            desc["file_path"] = str(abs_path) if abs_path else None
        except Exception:  # noqa: BLE001
            desc["file_path"] = None

    desc["uuid"] = uid
    return desc


# @beacon[
#   id=lightning-rod@_render_symbols_report_markdown,
#   slice_labels=f8-expand,nexus--glimpse-extension,nexus--md-preview,core-v1-keep,
#   kind=ast,
#   comment=render-symbols IN-BAND report: compose the '## WARNING Unresolved / ambiguous symbols' Markdown section appended to the bottom of the render. Lists each problem item (ambiguous / unresolved / out-of-scope / all-suppressed) with its candidate rows. Returns '' when there are no problem items (nothing appended). Deliberately plain Markdown so it renders cleanly in the same pseudo-document.
# ]
def _render_symbols_report_markdown(
    ambiguous_items: list[dict],
    unresolved_items: list[dict],
    out_of_scope_items: list[dict],
    all_suppressed_items: list[dict],
) -> str:
    """Compose the bottom-of-render report for non-cleanly-resolved symbols."""
    if not (ambiguous_items or unresolved_items or out_of_scope_items or all_suppressed_items):
        return ""
    lines: list[str] = ["## \u26a0\ufe0f Unresolved / ambiguous symbols", ""]

    def _emit(title: str, items: list[dict], with_candidates: bool) -> None:
        if not items:
            return
        lines.append(f"### {title}")
        lines.append("")
        for entry in items:
            lines.append(f"- `{entry.get('item', '')}`")
            if with_candidates:
                for c in entry.get("candidates") or []:
                    # Rich candidate row: uuid + name, then file_path and
                    # ast_qualname when the resolver/enrichment supplied them
                    # (a candidate with no resolvable path shows neither).
                    parts = [f"`{c.get('uuid', '')}` \u2014 {c.get('name', '')}"]
                    _fp = c.get("file_path")
                    if _fp:
                        parts.append(f"file: `{_fp}`")
                    _aq = c.get("ast_qualname")
                    if _aq:
                        parts.append(f"ast: `{_aq}`")
                    lines.append("    - " + "  \u2014  ".join(parts))
        lines.append("")

    _emit("Ambiguous (multiple in-scope, non-suppressed matches)", ambiguous_items, True)
    _emit("Unresolved (no match found)", unresolved_items, False)
    _emit("Out of scope (matched, but under no passed root)", out_of_scope_items, True)
    _emit("All-suppressed (matched in scope, but every match suppressed)", all_suppressed_items, True)
    return "\n".join(lines).rstrip("\n") + "\n"


# @beacon[
#   id=lightning-rod@_lightning_rod_from_cache,
#   role=async _lightning_rod_from_cache(mode, root_uuid, tags, query, query_mode, tag_match, as_markdown, output_file, sort_by, sort_direction, headings_only, since, match_scope),
#   slice_labels=f8-expand,nexus--glimpse-extension,nexus--md-preview,core-v1-keep,
#   kind=ast,
#   comment=LIGHTNING ROD internal orchestrator -- the temporary/in-memory counterpart to _glimpse_slice_group_from_cache, but PURELY cache-only (NO WebSocket, NO slice-group config, NO Phase 2/3/4). Resolves root_uuid prefix-tolerantly via the shared Layer-1 primitive resolve_uuid_like_node_handle, loads the /nodes-export cache, and dispatches on mode: 'gather' -> gather_tags_in_subtree (returns the sorted tag list; NO render); 'render_tags' -> build_tag_predicate (Option B prefix-family, NO postfix/deprecation semantics) -> build_selected_subtree_from_cache -> shared render tail; 'render_search' -> build_search_predicate (shlex 'smart' | 'regex') -> build_selected_subtree_from_cache -> shared render tail. match_scope (SELECTION-stage scope knob: 'name' = title only | 'name_and_note' = default title+body) is validated loudly at this boundary then threaded into ALL THREE modes' harvest/predicate (gather_tags_in_subtree / build_tag_predicate / build_search_predicate) and echoed in render_scope.lightning.match_scope. This is the THIRD cell of the Stage-1 SELECTION truth table (slice=is_slice_member, raw-dump=lambda True, lightning-rod=custom predicate), running Phase-1-only and skipping presentation policy by design. since='curated' is rejected here (no slice tag set defines 'curated'); live-GUI-sync is never supported. Reuses _render_cache_subtree_glimpse verbatim, so Lightning Rod output is structurally identical to every other cache-sourced GLIMPSE.
# ]
async def _lightning_rod_from_cache(
    *,
    mode: str,
    root_uuid: str,
    tags: "list[str] | None" = None,
    query: str | None = None,
    query_mode: str = "smart",
    tag_match: str = "prefix",
    as_markdown: bool = True,
    output_file: str | None = None,
    sort_by: str | None = None,
    sort_direction: str = "asc",
    headings_only: bool = False,
    since: str | None = None,
    match_scope: str = "name_and_note",
    descend_policy: str = "all",
    symbols: "list[str] | None" = None,
    root_uuids: "list[str] | None" = None,
    favor: str = "uuid",
) -> dict:
    """Lightning Rod: temporary/in-memory cache-only selection + render.

    Three modes over a single ``root_uuid`` scope, all projected from the
    /nodes-export cache through the SAME universal pipeline slice groups use --
    but Phase-1-only (SELECTION), with NO presentation policy (Phases 2-4) and
    NO slice-group persistence, NO WebSocket, NO Workflowy-UI involvement:

      * ``gather``         -- return the sorted, de-duped set of tags found
        anywhere (name or note) under ``root_uuid``. NO render; this is the
        discovery call that feeds a follow-up ``render_tags``.
      * ``render_tags``    -- render the subtree filtered to nodes carrying any
        of ``tags``. Option-B PREFIX-FAMILY matching (a stem admits extended
        segments), with ZERO deprecation/suppress/expand postfix semantics.
      * ``render_search``  -- render the subtree filtered by a free-text
        ``query`` (``query_mode='smart'`` shlex boolean/glob, or ``'regex'``).

    Shared render knobs (``as_markdown``/``sort_by``/``sort_direction``/
    ``headings_only``/``since``/``output_file``) have identical semantics to
    ``glimpse`` and are honored by the shared ``_render_cache_subtree_glimpse``
    tail. ``since='curated'`` is REJECTED (a Lightning Rod has no slice tag set
    to define 'curated'); item-count (``last N``) and time-window ``since`` are
    supported. Live-GUI-sync is never supported for Lightning Rod.
    """
    client = get_client()

    _mode = str(mode or "").strip().lower()
    if _mode not in ("gather", "render_tags", "render_search", "render_symbols"):
        return {
            "success": False,
            "error": (
                f"Unknown Lightning Rod mode {mode!r}; use 'gather', "
                "'render_tags', 'render_search', or 'render_symbols'."
            ),
        }

    # RENDER_SYMBOLS (dynamic tag-free beacon slice) is a self-contained branch:
    # it does its OWN multi-root resolution + per-symbol/UUID resolution + scope
    # + absolute-suppression filtering, then feeds the resolved set through the
    # SAME build_selected_subtree_from_cache -> _render_cache_subtree_glimpse
    # tail every other mode uses. It does NOT use the single-root `root_uuid`
    # resolution below, so we dispatch to it here before that path.
    if _mode == "render_symbols":
        _dp = str(descend_policy or "all").strip().lower()
        if _dp == "stop_at_child_anchors":
            return {"success": False, "error": "descend_policy='stop_at_child_anchors' is not meaningful for Lightning Rod render_symbols: symbols resolve to an explicit node set scoped by root_uuids, not a descendant walk."}
        return await _lightning_rod_render_symbols(
            symbols=symbols,
            root_uuids=root_uuids if root_uuids is not None else (
                [root_uuid] if str(root_uuid or "").strip() else []
            ),
            favor=favor,
            as_markdown=as_markdown,
            output_file=output_file,
            sort_by=sort_by,
            sort_direction=sort_direction,
            headings_only=headings_only,
            since=since,
        )

    # SELECTION-stage scope knob (title-only vs title+body). Validated loudly
    # here at the tool boundary; the pure predicate/harvest helpers fail SAFE
    # to name+note on any unrecognized value, but the surface should reject a
    # typo rather than silently widen scope. Applies to ALL THREE modes
    # (gather, render_tags, render_search).
    _match_scope = str(match_scope or "name_and_note").strip().lower()
    if _match_scope not in ("name", "name_and_note"):
        return {
            "success": False,
            "error": (
                f"Unknown match_scope {match_scope!r}; use 'name' (match tags/"
                "text in the node TITLE only) or 'name_and_note' (default -- "
                "match in title AND note body)."
            ),
        }

    _root = str(root_uuid or "").strip()
    if not _root:
        # NOTE: root_uuid=None is reserved for a FUTURE default-root option
        # (an extension setting). No default exists yet, so require it now.
        return {
            "success": False,
            "error": (
                "root_uuid is required for Lightning Rod (a default-root option "
                "is a planned future enhancement, not yet available)."
            ),
        }

    # `since='curated'` GUARD -- meaningless for Lightning Rod (no slice tag set
    # defines 'curated'). Mirrors the bare-root_uuid RAW-DUMP guard. Item-count
    # ('last N', needs no sort) and time-window since are fine and flow through
    # the shared tail.
    if isinstance(since, str) and since.strip().lower() == "curated":
        return {
            "success": False,
            "error": (
                "since='curated' requires a slice_group -- it is meaningless for "
                "Lightning Rod, which has no persisted slice/tag set to define "
                "'curated'. Use a time window (e.g. since='1w') or an item count "
                "(since='last 20') instead."
            ),
        }

    # Build the cache map (the ONLY dependency -- no WebSocket, no config read).
    try:
        all_nodes = client._get_nodes_export_cache_nodes() or []
    except Exception as e:  # noqa: BLE001
        return {
            "success": False,
            "error": (
                f"/nodes-export cache unavailable ({e}); call "
                "workflowy_refresh_nodes_export_cache and retry."
            ),
        }
    cache_by_id: dict[str, dict[str, Any]] = {
        str(n["id"]): n for n in all_nodes if isinstance(n, dict) and n.get("id")
    }

    # Root resolution via the shared UUID-OR-AP-ID resolver (UUID exact ->
    # unique prefix -> [ap:CORE] AP-ID; NO source-code symbol). Lightning Rod's
    # root_uuid is a generic Workflowy subtree scope; symbols belong ONLY in
    # render_symbols' `symbols` list, not in the root slot.
    from .client.api_client_nexus import resolve_uuid_or_anchor_point_handle
    handle = resolve_uuid_or_anchor_point_handle(_root, cache_by_id)
    if handle.get("resolved_uuid"):
        resolved = str(handle["resolved_uuid"])
    else:
        # Ambiguous / missing -> the shared envelope (bare; no group fields).
        return _cache_root_resolution_error(handle, display=str(root_uuid))

    _descend_policy = str(descend_policy or "all").strip().lower()
    if _descend_policy not in ("all", "stop_at_child_anchors"):
        return {"success": False, "error": f"Unknown descend_policy {descend_policy!r}; use 'all' or 'stop_at_child_anchors'."}
    _boundary_predicate = None
    if _descend_policy == "stop_at_child_anchors":
        try:
            _anchor_tags, _gtags, _dparent, _settings_reply = await _resolve_note_session_config(None)
        except Exception as e:  # noqa: BLE001
            return {"success": False, "error": ("descend_policy='stop_at_child_anchors' needs the live anchor-tag config, which could not be read (" + str(e) + "). Open Workflowy (with the GLIMPSE extension connected) and retry, or omit descend_policy.")}
        _boundary_predicate = build_anchor_boundary_predicate(
            _anchor_tags,
            local_postfixes=_local_anchor_postfixes_from_reply(_settings_reply),
        )

    # ---- MODE: gather -----------------------------------------------------
    #
    # INTENTIONAL SERIALIZATION SEAM -- do NOT "unify" this into the node-tree
    # render tail. gather produces a TAG SET, not a node tree, so its correct
    # serializer is the pure tag-domain function render_tags_outline() (the
    # sibling of the node-tree composer _build_markdown_preview_from_tree),
    # NOT _render_cache_subtree_glimpse (which operates on an already-final
    # NODE subtree and would require a fake tree here). The universal pipeline
    # is re-unified at the FINAL-STRING delivery boundary (every mode yields
    # one human-readable rendered string), not by forcing a tag set through
    # the tree sort/since/compose machinery. This bypass is by design.
    if _mode == "gather":
        gathered = gather_tags_in_subtree(cache_by_id, resolved, match_scope=_match_scope, boundary_predicate=_boundary_predicate)
        if gathered is None:
            return {
                "success": False,
                "error": (
                    f"root_uuid {resolved!r} could not be walked from the "
                    "/nodes-export cache; refresh the cache and retry."
                ),
            }
        # `tags` stays the LITERAL gathered set (data truth). `preview_text` is
        # the prefix-grouped, hyphen-segment-nested outline (which MAY add
        # synthesized parent headers for readability -- those live ONLY in the
        # text, never in `tags`). Named `preview_text` (not preview_markdown)
        # because it is deliberately raw text, not Markdown; it is the same
        # "one rendered string" slot every other mode fills, just from the tag
        # serializer. The forthcoming modal path calls the SAME
        # render_tags_outline() so the two surfaces cannot drift.
        return {
            "success": True,
            "_source": "lightning_rod_gather",
            "root_uuid": resolved,
            "mode": "gather",
            "tags": gathered,
            "tag_count": len(gathered),
            "preview_text": render_tags_outline(gathered),
            # Shared composer (ONE scope authority with the modal handler's
            # lightning cell): the OPAQUE `selection` shape {mode:'gather', +
            # match_scope}. The composer DERIVES selection_kind='gather' +
            # content_format='raw_text' + tree_mode='root_only' from
            # selection.mode (NO legacy flat selection_kind/tags/query mirrors).
            # Phase E4 SERVER-AS-ORIGINATOR: ONE RenderProjectionSpec
            # (lightning_rod cell, gather selection), root overridden with the
            # resolved root, composed via the E1 bridge (which derives the
            # gather raw_text/root_only content contract from selection.mode).
            "render_scope": _compose_render_scope_from_spec(
                RenderProjectionSpec.normalize_from_glimpse_args(
                    lightning={
                        "mode": "gather",
                        "match_scope": _match_scope,
                    },
                    descend_policy=_descend_policy,
                ).with_overrides(root_uuid=resolved),
            ),
        }

    # ---- Build the SELECTION predicate for the two render modes -----------
    # selection_kind is still used for the `_source` suffix; the old
    # `workflowy_search_equivalent` local is GONE -- _compose_render_scope now
    # DERIVES that display-only flag from selection.mode (no caller mirror).
    selection_kind: str
    if _mode == "render_tags":
        _tags = [str(t) for t in (tags or []) if str(t).strip()]
        if not _tags:
            return {
                "success": False,
                "error": (
                    "render_tags requires a non-empty `tags` list (call "
                    "lightning_rod mode='gather' first to discover the tags "
                    "under this root)."
                ),
            }
        if str(tag_match or "prefix").strip().lower() not in ("prefix", "exact"):
            return {
                "success": False,
                "error": f"Unknown tag_match {tag_match!r}; use 'prefix' or 'exact'.",
            }
        # v1 supports Option-B PREFIX family matching. 'exact' is accepted in
        # the surface for future-friendliness but not yet a distinct code path;
        # reject it loudly rather than silently behaving as 'prefix'.
        if str(tag_match or "prefix").strip().lower() == "exact":
            return {
                "success": False,
                "error": (
                    "tag_match='exact' is not implemented in v1 (only 'prefix' "
                    "family matching). Omit tag_match or pass 'prefix'."
                ),
            }
        member_predicate = build_tag_predicate(_tags, match_scope=_match_scope)
        selection_kind = "tags"
    else:  # render_search
        _q = query if isinstance(query, str) else ""
        if not _q.strip():
            return {
                "success": False,
                "error": "render_search requires a non-empty `query` string.",
            }
        try:
            member_predicate = build_search_predicate(
                _q, query_mode=query_mode, match_scope=_match_scope
            )
        except LightningRodQueryError as e:
            # Malformed/empty query (bad regex, unbalanced quotes, no terms).
            # Fail LOUD -- never a silent empty slice.
            return {
                "success": False,
                "error": str(e),
                "error_type": "lightning_rod_query_error",
            }
        selection_kind = "search"

    # ---- Stage 1 SELECTION: minimal subtree via the generic primitive -----
    # (Phase-1 ONLY; NO Phase 2/3/4 -- Lightning Rod has no presentation
    # policy, exactly like the raw-dump root GLIMPSE.) exclude_completed uses
    # the server-side GLIMPSE policy (completed subtrees pruned at admit time;
    # root exempt), consistent with every other cache-sourced GLIMPSE path.
    final_subtree = build_selected_subtree_from_cache(
        cache_by_id,
        resolved,
        member_predicate,
        exclude_completed=SERVER_SIDE_GLIMPSE_EXCLUDE_COMPLETED,
        boundary_predicate=_boundary_predicate,
    )
    if final_subtree is None:
        return {
            "success": False,
            "error": (
                f"root_uuid {resolved!r} could not be projected from the "
                "/nodes-export cache; refresh the cache and retry."
            ),
        }

    # ---- Stage 3 RENDER TAIL (shared, verbatim) ---------------------------
    # ONE spec, built at this originating surface, drives BOTH the render_scope
    # echo AND the shared render tail; no render-request scalar crosses into the
    # tail. The opaque `lightning` selection carries the render_tags/
    # render_search request verbatim (the composer derives the display-only
    # selection_kind + content/tree contract from selection.mode). as_markdown
    # MUST be truthful here -- it is a render-request knob (output FORMAT) and
    # the spec is now the SOLE authority the tail reads it from; omitting it
    # (defaulting True) would silently render Markdown for an as_markdown=False
    # request. root overridden with the resolved root.
    _render_spec = RenderProjectionSpec.normalize_from_glimpse_args(
        lightning=(
            {
                "mode": "render_tags",
                "tags": [str(t) for t in (tags or [])],
                "match_scope": _match_scope,
            }
            if _mode == "render_tags"
            else {
                "mode": "render_search",
                "query": query if isinstance(query, str) else "",
                "query_mode": str(query_mode or "smart"),
                "match_scope": _match_scope,
            }
        ),
        match_scope=_match_scope,
        descend_policy=_descend_policy,
        sort_by=sort_by,
        sort_direction=sort_direction,
        since=str(since or ""),
        headings_only=headings_only,
        as_markdown=as_markdown,
    ).with_overrides(root_uuid=resolved)
    _source_meta: dict[str, Any] = {
        "_source": f"lightning_rod_{selection_kind}",
        "root_uuid": resolved,
        "mode": _mode,
        "render_scope": _compose_render_scope_from_spec(_render_spec),
    }
    return _render_cache_subtree_glimpse(
        spec=_render_spec,
        final_subtree=final_subtree,
        cache_by_id=cache_by_id,
        output_file=output_file,
        source_meta=_source_meta,
    )


# @beacon[
#   id=slice-groups@_glimpse_slice_group_from_cache,
#   role=async _glimpse_slice_group_from_cache(slice_group, as_markdown, output_file, sort_by, sort_direction, target_tab),
#   slice_labels=f8-expand,nexus--glimpse-extension,nexus--md-preview,core-v1-keep,
#   kind=ast,
#   comment=Cache-only GLIMPSE path (no DOM/extract_dom). Reads the live slice-group config (tab-agnostic get_slice_group_config -- the ONLY WS touch, for OPTIONS not DOM), resolves the requested slice_group id-OR-name via the SHARED Layer-1 _resolve_slice_group_handle (exact id -> unique 'grp-' prefix -> case-insensitive name fallback -- the SAME resolver the push path uses, so the two can't drift), derives its root_uuid + active prefixes, builds the minimal slice subtree straight from the /nodes-export cache via build_slice_subtree_from_cache (Phase 1, no DOM), applies the Phase-2 plan, and hands the final subtree to the SHARED _render_cache_subtree_glimpse tail (same renderer the live-DOM GLIMPSE uses). Output is structurally identical to a live-DOM GLIMPSE of the same expanded slice -- proving GLIMPSE is universal across DOM and cache. This is the hump-clearing capability that lets a session be initialized with NO human at the Workflowy GUI (replayable inside an automated agent loop).
# ]
async def _glimpse_slice_group_from_cache(
    *,
    slice_group: str,
    as_markdown: bool,
    output_file: str | None,
    sort_by: str | None,
    sort_direction: str,
    target_tab: str | None,
    headings_only: bool = False,
    since: str | None = None,
    root_uuid_override: str | None = None,
    match_scope: str = "name_and_note",
    descend_policy: str = "all",
    focus: dict[str, Any] | None = None,
) -> dict:
    """GLIMPSE a slice group straight from the /nodes-export cache (no DOM).

    The universal GLIMPSE function has, until now, required a live Workflowy
    expansion state read over the WebSocket (``extract_dom``). This path keeps
    GLIMPSE's OUTPUT identical but sources its INPUT from the cache instead:
    given a slice-group id (or name), it resolves the group's ``root_uuid`` +
    base prefixes, projects the slice subtree from the cache, and renders it
    through the exact same composer. No human, no live expansion state.

    The ONLY WebSocket touch is the tab-agnostic ``get_slice_group_config``
    read for the slice-group config/options (NOT a DOM extraction); it fails
    loudly if no Workflowy tab is reachable, exactly like the other
    slice-group tools.

    ``root_uuid_override`` (the COMBINED slice_group+root_uuid mode): when a
    non-empty UUID is supplied, it REPLACES the group's stored default
    ``root_uuid`` as the projection SCOPE, while the group still contributes
    its tag prefixes + postfix policy (and, in future, its default sort). This
    is the 'run my <group> lens, but rooted HERE' capability -- e.g. point a
    lens at a descendant of a suppression node to spotlight what was
    suppressed. There is DELIBERATELY no containment check: the override root
    need not be an ancestor/descendant of the group's default root; any
    cache-present node is a valid scope (the projection is oblivious to how the
    two relate -- a first-class feature, not a constraint). The override UUID
    is resolved prefix-tolerantly against the cache, exactly like the bare
    ``root_uuid`` RAW-DUMP path. When None (the default), the group's stored
    root_uuid is used unchanged (byte-for-byte prior behavior).
    """
    client = get_client()

    # Normalize sort args defensively, same policy as the DOM GLIMPSE path.
    _sort_by = str(sort_by).strip().lower() if sort_by else None
    if _sort_by not in ("created", "modified"):
        _sort_by = None
    _sort_dir = str(sort_direction or "asc").strip().lower()
    if _sort_dir not in ("asc", "desc"):
        _sort_dir = "asc"

    # LOUD GUARD -- full-mode (as_markdown=False) + output_file is NOT supported
    # for the slice-group cache path, BY DESIGN. NOTE: this is NOT a parity gap
    # -- the slice content IS now fully correct in every other quadrant (Phase
    # 1 membership + Phase 2 plan + Phase 3 collapse/expand application give
    # byte-for-byte parity with an F8'd live GLIMPSE). The block here is purely
    # about the DISK WRITER: the live-DOM full-mode disk writer
    # (_write_glimpse_as_terrain) is the WRONG machine for a cache slice -- it
    # does its OWN workflowy_scry(node_id) + DOM<->API merge to recover the
    # complete subtree and annotate hidden children, IGNORING our already-
    # correct final_subtree. Pointing it at a slice group's root_uuid would
    # SCRY the ENTIRE root subtree and re-inflate every node the slice pruned --
    # silently producing a JSON that does NOT match the slice. Rather than emit
    # that wrong file (a 3am footgun), we fail loudly with an actionable
    # message. A real cache-slice terrain export would need its own writer that
    # serializes final_subtree directly (no SCRY, no DOM merge); that is a
    # deliberate future feature, not a bolt-on. The other three quadrants all
    # work: markdown+file writes a .md, markdown/full WITHOUT a file return
    # preview_markdown/preview_tree.
    if output_file is not None and not as_markdown:
        return {
            "success": False,
            "error": (
                "Full-mode (as_markdown=False) disk export via output_file is not "
                "supported for a slice_group GLIMPSE. The full-mode disk writer "
                "reconstructs the tree from a live-DOM<->API merge, which would "
                "re-inflate the nodes the slice pruned and write a JSON that does "
                "NOT match the slice. Use one of: (a) as_markdown=True with "
                "output_file to write a compact .md of the slice; (b) omit "
                "output_file to get the in-memory preview_tree (full mode) or "
                "preview_markdown (markdown mode); or (c) the live-DOM GLIMPSE "
                "(no slice_group) if you specifically need terrain JSON on disk."
            ),
        }

    # 1) Read the LIVE slice-group config (tab-agnostic; the only WS touch --
    #    for OPTIONS, not DOM). Fails loudly when no tab is reachable.
    try:
        groups, active_id, postfixes, global_never, _reply = (
            await _resolve_slice_group_config(target_tab)
        )
    except Exception as e:  # noqa: BLE001
        return {"success": False, "error": str(e)}

    if not isinstance(groups, list) or not groups:
        return {
            "success": False,
            "error": (
                "No slice groups are configured on the target Workflowy tab. "
                "Create one (create_slice_group) or call list_slice_groups."
            ),
        }

    # 2) Resolve the requested slice_group id-OR-name via the SHARED Layer-1
    #    handle resolver (exact-id -> unique 'grp-' prefix -> case-insensitive
    #    NAME fallback; ambiguous name -> colliding_ids; none -> id error). The
    #    push path uses the SAME resolver, so the two can never drift.
    chosen, _grp_err = _resolve_slice_group_handle(groups, slice_group)
    if _grp_err is not None:
        return _grp_err
    root_uuid = str(chosen.get("root_uuid") or "").strip()
    if not root_uuid:
        return {
            "success": False,
            "error": (
                f"Slice group {chosen.get('name')!r} (id={chosen.get('id')!r}) has no "
                "root_uuid, so it cannot scope a server-side slice projection. "
                "Set its Root UUID (update_slice_group) and retry."
            ),
        }

    # Stored prefixes are canonical ('#'-less); normalize defensively for parity
    # with the F8 expansion-plan handler.
    prefixes = chosen.get("prefixes") or []
    active_prefixes = [str(p).lstrip("#").strip() for p in prefixes if str(p).strip()]
    if not active_prefixes:
        return {
            "success": False,
            "error": (
                f"Slice group {chosen.get('name')!r} (id={chosen.get('id')!r}) has no "
                "tag prefixes, so the slice would be empty. Add prefixes "
                "(update_slice_group) and retry."
            ),
        }

    # 3) Build the cache map the Phase-1 subtree builder consumes (flat node
    #    list keyed by id; each node carries parent_id/priority). Same idiom as
    #    the F8 handler and the bulk handlers.
    try:
        all_nodes = client._get_nodes_export_cache_nodes() or []
    except Exception as e:  # noqa: BLE001
        return {
            "success": False,
            "error": (
                f"/nodes-export cache unavailable ({e}); call "
                "workflowy_refresh_nodes_export_cache and retry."
            ),
        }
    cache_by_id: dict[str, dict[str, Any]] = {
        str(n["id"]): n for n in all_nodes if isinstance(n, dict) and n.get("id")
    }

    # 3b) ROOT_UUID OVERRIDE (the COMBINED slice_group+root_uuid mode). When an
    #     override was supplied, it REPLACES the group's stored default root as
    #     the projection SCOPE (the group still contributes tags/policy). We
    #     resolve it prefix-tolerantly against the SAME cache map, using the
    #     SAME shared UUID-OR-AP-ID resolver the bare-root RAW-DUMP path uses, so
    #     the two root_uuid resolution paths cannot drift. A root_uuid is a
    #     GENERIC Workflowy node, so the override may be a UUID (exact/prefix)
    #     OR an [ap:CORE] anchor-point handle (never a source-code symbol). NO
    #     containment check by design (any cache-present node is a valid scope;
    #     see the docstring).
    if isinstance(root_uuid_override, str) and root_uuid_override.strip():
        from .client.api_client_nexus import resolve_uuid_or_anchor_point_handle
        _ov = root_uuid_override.strip()
        _ov_handle = resolve_uuid_or_anchor_point_handle(_ov, cache_by_id)
        if _ov_handle.get("resolved_uuid"):
            root_uuid = str(_ov_handle["resolved_uuid"])
        else:
            # Ambiguous / missing -> the shared envelope, carrying the group
            # fields + the 'override' wording this path uses.
            return _cache_root_resolution_error(
                _ov_handle,
                display=str(root_uuid_override),
                label="root_uuid override",
                extra={
                    "group_id": chosen.get("id"),
                    "group_name": chosen.get("name"),
                },
            )

    _descend_policy = str(descend_policy or "all").strip().lower()
    if _descend_policy not in ("all", "stop_at_child_anchors"):
        _descend_policy = "all"
    _boundary_predicate = None
    if _descend_policy == "stop_at_child_anchors":
        try:
            _anchor_tags, _gtags, _dparent, _settings_reply = await _resolve_note_session_config(target_tab)
        except Exception as e:  # noqa: BLE001
            return {"success": False, "error": ("descend_policy='stop_at_child_anchors' needs the live anchor-tag config, which could not be read (" + str(e) + "). Open Workflowy (with the GLIMPSE extension connected) and retry, or omit descend_policy.")}
        _boundary_predicate = build_anchor_boundary_predicate(
            _anchor_tags,
            local_postfixes=_local_anchor_postfixes_from_reply(_settings_reply),
        )

    # 4) Phases 1->4 (NO DOM) via the SHARED slice-projection funnel
    #    (project_slice_final_subtree in f8_slice_policy): Phase 1 membership
    #    subtree -> Phase 2 expansion plan -> Phase 3 collapse/expand apply ->
    #    Phase 4 render-only zombie prune (drop the childless collapsed
    #    contraction leaves Phase 3 leaves behind -- the deliberate
    #    cache-render-only divergence from the live Workflowy expansion state).
    #    The Apply-slice docked modal (_handle_render_slice_modal) calls the
    #    SAME funnel, so the slice-group GLIMPSE and the modal can never diverge
    #    on the projection (incl. Phase 4) by construction. When a root_uuid
    #    override was applied above, `root_uuid` is that override (the group's
    #    tags/policy still drive membership + the Phase-2 plan).
    _pf_deprecated = postfixes.get("deprecated", DEFAULT_DEPRECATED_POSTFIX)
    _pf_auto = postfixes.get("auto_expand", DEFAULT_AUTO_EXPAND_POSTFIX)
    _pf_suppress = postfixes.get("suppress", DEFAULT_SUPPRESS_POSTFIX)
    try:
        final_subtree, plan, _prune_meta = project_slice_final_subtree(
            cache_by_id,
            root_uuid,
            active_prefixes,
            auto_expand_postfix=_pf_auto,
            suppress_postfix=_pf_suppress,
            deprecated_postfix=_pf_deprecated,
            global_never_expand_tags=global_never,
            # SERVER-SIDE GLIMPSE completed-node policy (hardcoded). Pruned at
            # Phase-1 admit time, so a completed ancestor hides its whole
            # subtree and no --expand postfix can un-hide it. See the policy
            # block in f8_slice_policy.
            exclude_completed=SERVER_SIDE_GLIMPSE_EXCLUDE_COMPLETED,
            # SELECTION-stage scope: 'name' restricts slice membership to node
            # TITLES; 'name_and_note' (default) keeps Workflowy-search parity.
            # Pure pass-through to Phase-1 membership; Phase-2 --expand/
            # --suppress/--deprecated classification is untouched (orthogonal).
            match_scope=match_scope,
            boundary_predicate=_boundary_predicate,
        )
    except SliceProjectionInvariantError as e:
        # Fail CLOSED + loud: a contraction node survived Phase 3 with children
        # (broken upstream invariant). Never emit a corrupt render.
        return {
            "success": False,
            "error": f"Slice projection invariant violated: {e}",
            "group_id": chosen.get("id"),
            "group_name": chosen.get("name"),
        }
    if final_subtree is None:
        return {
            "success": False,
            "error": (
                f"Slice group root_uuid {root_uuid!r} is not present in the "
                "/nodes-export cache; call workflowy_refresh_nodes_export_cache "
                "and retry (or fix the group's Root UUID)."
            ),
            "group_id": chosen.get("id"),
            "group_name": chosen.get("name"),
        }
    _plan_warnings = list((plan or {}).get("warnings") or [])

    # 4c) `since` FORM-B (curation cursor) PIVOT computation. Only for
    #     since="curated": the pivot is the branch-date of the MOST RECENT node
    #     under root that carries ANY tag matching an active prefix -- INCLUDING
    #     deprecated/suppressed variants (a --deprecated / --suppress tag is a
    #     curation act; the user must not re-see it). We enumerate that curated
    #     set from the CACHE (independent of Phase-1 visibility, since a fully-
    #     deprecated node is curated yet NOT a slice member) and take the max
    #     branch-date via the SAME branch-date rule the sort uses. The prune in
    #     the shared tail then keeps everything strictly newer than that pivot =
    #     the uncurated tail. Requires an active sort (the pivot is a branch-
    #     DATE); guarded in glimpse() before we get here. Form A (a time window)
    #     leaves since_pivot_ts None and is computed data-relative in the tail.
    _since_pivot_ts: int | None = None
    if isinstance(since, str) and since.strip().lower() == "curated":
        if _sort_by not in ("created", "modified"):
            return {
                "success": False,
                "error": (
                    "since='curated' requires an active sort (sort_by='created' "
                    "or 'modified') to define each branch's date. Pass a sort_by "
                    "and retry."
                ),
                "group_id": chosen.get("id"),
                "group_name": chosen.get("name"),
            }
        _since_pivot_ts = _compute_curated_high_water_mark(
            cache_by_id=cache_by_id,
            root_uuid=root_uuid,
            active_prefixes=active_prefixes,
            sort_by=_sort_by,
            direction=_sort_dir,
        )
        # If NOTHING under root is curated yet (no tag from the group anywhere),
        # there is no high-water mark -> the ENTIRE subtree is "new since last
        # curated". Leaving _since_pivot_ts None makes the tail treat it as
        # "no resolvable pivot" and NOT prune, which is exactly right: show all.

    # 5+6) Render + optional disk write via the SHARED cache-subtree renderer
    #      (identical tail for the slice-group path and the bare-root_uuid
    #      path). Slice-specific payload keys + any Phase-2 warnings ride along
    #      via source_meta.
    # ONE spec, built at this originating surface, drives BOTH the render_scope
    # echo AND the shared render tail. Phase E4 SERVER-AS-ORIGINATOR: build the
    # RenderProjectionSpec from the MCP-arg surface (slice or slice_override
    # cell), then override with the RESOLVED group id/name + resolved (possibly
    # overridden) root so both the echo AND the projection see the RESOLVED
    # scope (invariant 4). kind is set explicitly from the override presence
    # (slice_override when an override root was applied, else slice). No
    # render-request scalar crosses into the tail; the opaque spec carries them
    # all (as_markdown / sort / since / headings_only / root_uuid).
    # search_too_many_variants is a modal/CPY concern, not computed on this
    # content-return path.
    _slice_spec = RenderProjectionSpec.normalize_from_glimpse_args(
        slice_group=str(chosen.get("id") or ""),
        root_uuid=(
            root_uuid_override
            if isinstance(root_uuid_override, str) and root_uuid_override.strip()
            else None
        ),
        # FOCUS (Feature 2): the docked modal's currently-selected row triple.
        # When present, the slice render is that row's focused option-Y view
        # (breadcrumb + subtree) instead of the whole slice document -- the
        # 'GLIMPSE what the modal is showing right now' capability. None =>
        # the whole slice (byte-for-byte prior behavior).
        focus=focus,
        match_scope=match_scope,
        descend_policy=_descend_policy,
        sort_by=_sort_by,
        sort_direction=_sort_dir,
        since=str(since or ""),
        headings_only=headings_only,
        as_markdown=as_markdown,
    ).with_overrides(
        kind=(
            "slice_override"
            if isinstance(root_uuid_override, str) and root_uuid_override.strip()
            else "slice"
        ),
        group_id=chosen.get("id"),
        group_name=chosen.get("name"),
        root_uuid=str(root_uuid),
    )
    _source_meta: dict[str, Any] = {
        "_source": "cache_slice_group",
        "group_id": chosen.get("id"),
        "group_name": chosen.get("name"),
        "render_scope": _compose_render_scope_from_spec(_slice_spec),
    }
    if _descend_policy != "all":
        _source_meta["descend_policy"] = _descend_policy
    if _plan_warnings:
        _source_meta["warnings"] = _plan_warnings
    # Phase-4 observability: how many collapsed-contraction zombie leaves were
    # dropped from the render (the deliberate cache-render-only divergence from
    # the live Workflowy expansion state). Rides into the GLIMPSE payload so an
    # agent/user can see the slice actually shrank.
    _pruned_zombies = int((_prune_meta or {}).get("pruned_zombie_count") or 0)
    if _pruned_zombies:
        _source_meta["pruned_collapsed_zombie_count"] = _pruned_zombies
    return _render_cache_subtree_glimpse(
        spec=_slice_spec,
        final_subtree=final_subtree,
        cache_by_id=cache_by_id,
        output_file=output_file,
        source_meta=_source_meta,
        since_pivot_ts=_since_pivot_ts,
        since_form=(
            "curated"
            if isinstance(since, str) and since.strip().lower() == "curated"
            else None
        ),
        # DEPRECATED-BODY SUPPRESSION (ap:DEPBOD): Phase 2's surviving-
        # --deprecated header-only set rides inside `plan`. This is the SLICE
        # originator, so it forwards it as an OPERAND to the shared tail (the
        # bare-root / Lightning Rod originators pass nothing -> None -> no
        # suppression, correct by construction).
        body_suppressed_ids=(plan or {}).get("body_suppressed_ids") or None,
    )


# @beacon[
#   id=slice-groups@_glimpse_push_slice_to_modal,
#   slice_labels=f8-expand,nexus--glimpse-extension,nexus--md-preview,ra-websocket,core-v1-keep,
#   kind=ast,
#   comment=PUSH-TO-MODAL path for glimpse(push_to_modal=True): instead of RETURNING the rendered content to the agent, it COMMANDS the target Workflowy tab to render the requested SERVER-SIDE SCOPE into its docked Markdown modal -- the server-push twin of a human clicking APPLY. Handles the full (slice_group, root_uuid) truth table: slice_group only (resolve id-or-name -> canonical group_id via the SHARED Layer-1 _resolve_slice_group_handle -- the SAME id/prefix/case-insensitive-name resolver _glimpse_slice_group_from_cache uses), root_uuid only (resolve prefix-tolerantly via the SHARED resolve_uuid_like_node_handle -> a RAW-DUMP push, the zero-token 'show me this anchor' command), or BOTH (slice lens scoped to an override root). All resolution happens HERE (before the round-trip) so a bad group name / missing UUID fails loudly early. Sends a Direction-A 'apply_slice_in_dock' frame carrying whichever of {group_id, root_uuid} are present + the AGENT-SUPPLIED sort/since as an EXPLICIT override (never the tab's global dock sort) via the generic _ws_request_response rail; returns the tab's ack. The tab-side dispatch invokes the ONE shared applySliceGroupIntoDock (same fn the APPLY button uses), so the dock render + (for a slice) live-GUI-sync watcher are identical to a manual Apply; a raw-dump push installs NO watcher (no search/plan). The caller (glimpse) guards a bare live-DOM push (neither scope) as the only error.
# ]
async def _glimpse_push_slice_to_modal(
    *,
    slice_group: str | None = None,
    root_uuid: str | None = None,
    sort_by: str | None,
    sort_direction: str,
    target_tab: str | None,
    since: str | None = None,
    lightning: dict[str, Any] | None = None,
    match_scope: str = "name_and_note",
    headings_only: bool = False,
    descend_policy: str = "all",
) -> dict:
    """Command the target tab to render a server-side scope into its docked modal.

    The server-push twin of the human APPLY button. Handles the SAME
    (slice_group, root_uuid) truth table the GLIMPSE tool exposes, so all three
    server-side scopes push into the docked Markdown modal through the ONE
    shared apply path (applySliceGroupIntoDock) the button uses:

      * slice_group ONLY        -> push the named F8 slice (group root + tags).
      * root_uuid ONLY          -> push a RAW DUMP of that subtree (no tags, no
                                   Phase 2/3/4) -- the zero-token
                                   'show me this anchor, in full' command.
      * slice_group + root_uuid -> push the group's lens SCOPED TO the override
                                   root (root_uuid replaces the group's default
                                   root).

    Resolution happens HERE (before the round-trip) so failures are loud and
    early: a slice_group id-or-name is resolved to a canonical group id via the
    SAME config read + _resolve_slice_group_handle (the shared Layer-1 id/
    prefix/case-insensitive-name resolver) _glimpse_slice_group_from_cache
    uses; a root_uuid (bare or override) is
    resolved prefix-tolerantly against the cache via the SAME shared Layer-1
    primitive the raw-dump GLIMPSE uses. We then issue a Direction-A
    ``apply_slice_in_dock`` command carrying whichever of {group_id, root_uuid}
    are present + the AGENT-SUPPLIED sort/since as an EXPLICIT override (never
    the tab's global dock sort), and return the tab's ack. The tab-side
    dispatch resolves the same scope truth table and renders through the ONE
    shared apply path, so a pushed render is identical to a manual Apply.

    The caller (``glimpse``) guarantees at least one of slice_group / root_uuid
    is present (a bare live-DOM push is rejected there).
    """
    client = get_client()

    # Normalize sort defensively, identical policy to the other GLIMPSE paths.
    _sort_by = str(sort_by).strip().lower() if sort_by else None
    if _sort_by not in ("created", "modified"):
        _sort_by = None
    _sort_dir = str(sort_direction or "asc").strip().lower()
    if _sort_dir not in ("asc", "desc"):
        _sort_dir = "asc"

    _slice_group = str(slice_group).strip() if isinstance(slice_group, str) else ""
    _root_in = str(root_uuid).strip() if isinstance(root_uuid, str) else ""

    # SELECTION-stage scope knob (title-only vs title+body). Normalized here;
    # forwarded into the apply_slice_in_dock frame so the tab's cache-render
    # handler threads it into the SAME Phase-1 membership predicate the
    # returning-content slice GLIMPSE uses. For a slice_group push it is the
    # top-level frame key; for a lightning push it is carried inside the
    # `lightning` sub-dict (all three lightning modes honor it). A bare
    # root_uuid RAW-DUMP push ignores it (no predicate); the glimpse()-level
    # guard already rejected a non-default value without a slice_group.
    _match_scope = str(match_scope or "name_and_note").strip().lower()
    if _match_scope not in ("name", "name_and_note"):
        _match_scope = "name_and_note"  # fail safe (surface already validated)
    _descend_policy = str(descend_policy or "all").strip().lower()
    if _descend_policy not in ("all", "stop_at_child_anchors"):
        _descend_policy = "all"

    # LIGHTNING ROD push (Dan, Aug 2026): the 4th push scope cell. A temporary
    # in-memory selection {mode, tags?, query?, query_mode?} scoped to
    # root_uuid (REQUIRED for lightning -- the modal's target root). Group-less
    # by definition, so it never combines with slice_group. Validated HERE
    # (loud + early, before the round-trip) exactly like the MCP lightning_rod
    # tool + the _handle_render_slice_modal lightning cell, then packed into the
    # apply_slice_in_dock frame; the tab-side dispatch forwards it to the SAME
    # shared apply fn and the SERVER injects the predicate at the one
    # projection point. gather is a valid push (raw-text tag outline in the
    # dock).
    _lightning = lightning if isinstance(lightning, dict) else None
    if _lightning is not None:
        if _slice_group:
            return {
                "success": False,
                "error": (
                    "Lightning Rod is group-less by definition; do not combine "
                    "a lightning push with slice_group."
                ),
            }
        _lmode = str(_lightning.get("mode") or "").strip().lower()
        if _lmode not in ("gather", "render_tags", "render_search", "render_symbols"):
            return {
                "success": False,
                "error": (
                    f"Unknown Lightning Rod mode {_lmode!r}; use 'gather', "
                    "'render_tags', 'render_search', or 'render_symbols'."
                ),
            }
        # ROOTING differs by mode: render_symbols carries its own `root_uuids`
        # inside the selection (projection root = their LCA, resolved
        # server-side); every OTHER lightning mode scopes under the single
        # top-level root_uuid (the modal's target subtree).
        if _lmode != "render_symbols" and not _root_in:
            return {
                "success": False,
                "error": (
                    "Lightning Rod requires root_uuid (the subtree to scope the "
                    "selection under)."
                ),
            }
        if _lmode == "render_tags":
            _ltags = [str(t) for t in (_lightning.get("tags") or []) if str(t).strip()]
            if not _ltags:
                return {
                    "success": False,
                    "error": "render_tags requires a non-empty `tags` list.",
                }
        elif _lmode == "render_search":
            _lquery = str(_lightning.get("query") or "")
            if not _lquery.strip():
                return {
                    "success": False,
                    "error": "render_search requires a non-empty `query` string.",
                }
        elif _lmode == "render_symbols":
            # The DYNAMIC TAG-FREE BEACON SLICE push. Validate the shape here
            # (loud + early); the full resolve/scope/suppress/bucket/LCA runs
            # SERVER-SIDE in _handle_render_slice_modal via the shared
            # _project_render_symbols_from_cache (so the push and the MCP-return
            # path can't drift). No top-level root_uuid -- roots ride inside the
            # selection's root_uuids.
            _lsyms = [str(s) for s in (_lightning.get("symbols") or []) if str(s).strip()]
            if not _lsyms:
                return {
                    "success": False,
                    "error": (
                        "render_symbols requires a non-empty `symbols` list "
                        "(UUIDs and/or function/class/beacon names)."
                    ),
                }
            _lroots_raw = _lightning.get("root_uuids")
            if isinstance(_lroots_raw, str):
                _lroots_raw = [_lroots_raw]
            _lroots = [str(r) for r in (_lroots_raw or []) if str(r).strip()]
            if not _lroots:
                return {
                    "success": False,
                    "error": (
                        "render_symbols requires at least one root_uuid (single "
                        "or list) inside the selection to scope the resolution."
                    ),
                }
            _lfavor = str(_lightning.get("favor") or "uuid").strip().lower()
            if _lfavor not in ("uuid", "symbol"):
                return {
                    "success": False,
                    "error": (
                        f"Unknown favor {_lfavor!r}; use 'uuid' (default) or "
                        "'symbol'."
                    ),
                }
            if _descend_policy != "all":
                return {"success": False, "error": "descend_policy='stop_at_child_anchors' is not meaningful for Lightning Rod render_symbols: symbols resolve to an explicit node set scoped by root_uuids, not a descendant walk."}

    # These get filled by whichever scope(s) are present, then packed into the
    # frame. group_id/chosen stay None for a bare root_uuid push.
    group_id: str | None = None
    chosen: dict[str, Any] | None = None
    resolved_root: str | None = None

    # 1a) SLICE-GROUP scope (if any): read the LIVE config (tab-agnostic; fails
    #     loudly when no tab is reachable) and resolve the requested id-or-name
    #     to a canonical id -- the SAME resolution _glimpse_slice_group_from_
    #     cache uses (so a name works and an ambiguous/missing name fails BEFORE
    #     the round-trip; the tab-side render only resolves by id).
    if _slice_group:
        try:
            groups, _active_id, _postfixes, _global_never, _reply = (
                await _resolve_slice_group_config(target_tab)
            )
        except Exception as e:  # noqa: BLE001
            return {"success": False, "error": str(e)}

        if not isinstance(groups, list) or not groups:
            return {
                "success": False,
                "error": (
                    "No slice groups are configured on the target Workflowy tab. "
                    "Create one (create_slice_group) or call list_slice_groups."
                ),
            }

        # SHARED Layer-1 handle resolver -- the SAME resolution
        # _glimpse_slice_group_from_cache uses (exact-id -> unique 'grp-'
        # prefix -> case-insensitive NAME fallback; ambiguous name ->
        # colliding_ids; none -> id error). So a name works and an
        # ambiguous/missing name fails BEFORE the round-trip, identically to
        # the content-return path (the tab-side render only resolves by id).
        chosen, _grp_err = _resolve_slice_group_handle(groups, _slice_group)
        if _grp_err is not None:
            return _grp_err
        group_id = str(chosen.get("id") or "").strip()
        if not group_id:
            return {
                "success": False,
                "error": (
                    f"Resolved slice group {chosen.get('name')!r} has no id; cannot "
                    "push it to the modal. Call list_slice_groups."
                ),
            }

    # 1b) ROOT_UUID scope (bare raw-dump root, OR override root for a slice):
    #     resolve it prefix-tolerantly against the cache via the SAME shared
    #     Layer-1 primitive the raw-dump GLIMPSE + slice-override path use, so
    #     the three root_uuid resolution paths cannot drift. Fail loudly on a
    #     miss/ambiguity BEFORE the round-trip (the tab-side render only takes a
    #     resolved UUID). NO containment check vs the group's default root (any
    #     cache-present node is a valid scope -- a feature, not a constraint).
    if _root_in:
        # A root_uuid is a GENERIC Workflowy node, so the push/override root may
        # be a UUID (exact/prefix) OR an [ap:CORE] anchor-point handle (never a
        # source-code symbol) -- the SAME shared UUID-OR-AP-ID resolver the
        # bare-root RAW-DUMP + slice-override paths use, so the three root_uuid
        # resolution paths cannot drift.
        from .client.api_client_nexus import resolve_uuid_or_anchor_point_handle
        try:
            all_nodes = client._get_nodes_export_cache_nodes() or []
        except Exception as e:  # noqa: BLE001
            return {
                "success": False,
                "error": (
                    f"/nodes-export cache unavailable ({e}); call "
                    "workflowy_refresh_nodes_export_cache and retry."
                ),
            }
        _cache_by_id = {
            str(n["id"]): n for n in all_nodes
            if isinstance(n, dict) and n.get("id")
        }
        _rh = resolve_uuid_or_anchor_point_handle(_root_in, _cache_by_id)
        if _rh.get("resolved_uuid"):
            resolved_root = str(_rh["resolved_uuid"])
        else:
            # Ambiguous / missing -> the shared envelope (bare; no group fields).
            return _cache_root_resolution_error(_rh, display=str(root_uuid))

    # 2) Acquire the WS peer (same grace-wait GLIMPSE uses) and issue the
    #    Direction-A command, awaiting the tab's correlated ack. This is a
    #    tab-SPECIFIC command (it targets ONE tab's dock), so it is NOT
    #    tab_optional -- with multiple tabs and no target_tab the broker
    #    returns its actionable 'pick a tab' error, exactly like GLIMPSE.
    import os as _os
    _grace_s = float(_os.getenv("WORKFLOWY_GLIMPSE_WS_GRACE_S", "6.0"))
    ws_conn, ws_queue = await get_ws_connection_with_grace_wait(
        max_wait_seconds=_grace_s,
    )
    if not (ws_conn and ws_queue):
        return {
            "success": False,
            "error": (
                "No live Workflowy tab connected, so the slice cannot be pushed "
                "to the docked modal. Open Workflowy (with the GLIMPSE extension) "
                "and retry."
            ),
        }

    try:
        # SERVER-AS-ORIGINATOR: build ONE RESOLVED RenderProjectionSpec from the
        # resolved scope + the agent-supplied view knobs, and send it as ONE
        # opaque `render_spec` blob -- the SOLE scope/view contract on the wire.
        # There is a single source of truth at the push origin (the spec) and a
        # single wire shape (its blob); the tab-side apply_slice_in_dock
        # receiver reconstructs the spec from the blob and drives the shared
        # apply path from it.
        # LIGHTNING ROD opaque selection: normalize the raw MCP `lightning`
        # arg to the exact {mode, tags/query/query_mode | symbols/root_uuids/
        # favor, match_scope} opaque-selection shape the tab + the server
        # handler expect, BEFORE folding it into the spec, so the spec (and the
        # render_spec blob derived from it) carries the canonical selection
        # rather than the un-normalized arg. match_scope rides INSIDE the
        # lightning sub-dict (all three lightning modes honor it). None for a
        # slice / raw-dump push.
        _lpayload: dict[str, Any] | None = None
        if _lightning is not None:
            _lmode_out = str(_lightning.get("mode") or "").strip().lower()
            _lpayload = {
                "mode": _lmode_out,
                "match_scope": _match_scope,
            }
            if _lmode_out == "render_symbols":
                # render_symbols carries symbols/root_uuids/favor (NOT
                # tags/query); the server resolves them to the LCA + resolved-id
                # predicate via the shared projection core.
                _lroots_pack = _lightning.get("root_uuids")
                if isinstance(_lroots_pack, str):
                    _lroots_pack = [_lroots_pack]
                _lpayload["symbols"] = [str(s) for s in (_lightning.get("symbols") or [])]
                _lpayload["root_uuids"] = [str(r) for r in (_lroots_pack or [])]
                _lpayload["favor"] = str(_lightning.get("favor") or "uuid").strip().lower()
            else:
                # gather / render_tags / render_search.
                _lpayload["tags"] = [str(t) for t in (_lightning.get("tags") or [])]
                _lpayload["query"] = str(_lightning.get("query") or "")
                _lpayload["query_mode"] = str(_lightning.get("query_mode") or "smart").strip().lower()
        # THE ONE RESOLVED PUSH SPEC. Built from the resolved scope + the
        # agent-supplied view knobs + the canonical lightning selection. It is
        # the single authoritative request object for the push, and the frame
        # carries it as ONE opaque `render_spec` blob -- the SOLE scope/view
        # contract on the wire (no flat scope/view fields). The tab-side
        # apply_slice_in_dock receiver deserializes that blob and drives the
        # shared apply path from it.
        _push_spec = RenderProjectionSpec.normalize_from_glimpse_args(
            group_id=(group_id or None),
            root_uuid=(resolved_root or None),
            lightning=_lpayload,
            match_scope=_match_scope,
            descend_policy=_descend_policy,
            sort_by=_sort_by,
            sort_direction=_sort_dir,
            since=(since.strip() if isinstance(since, str) and since.strip() else ""),
            headings_only=headings_only,
        )
        _payload: dict[str, Any] = {
            "render_spec": _push_spec.to_render_spec_blob(),
        }
        ack = await client._ws_request_response(
            "apply_slice_in_dock",
            ws_connection=ws_conn,
            ws_queue=ws_queue,
            payload=_payload,
            target_tab=target_tab,
            timeout_s=20.0,
        )
    except Exception as e:  # noqa: BLE001
        return {"success": False, "error": str(e)}

    # The tab echoes success + a small summary. Surface it, augmenting with the
    # resolved scope(s) + the sort we commanded so the agent sees exactly what
    # was pushed. group_id/group_name are only present for a slice push; a bare
    # root_uuid push echoes root_uuid instead.
    #
    # ⭐ ACK-ON-RECEIPT (Dan, Aug 2026 -- the render_symbols push 20s-timeout
    # fix, [ap:TMO20S]). The tab now acks IMMEDIATELY once the command is
    # received and the socket is confirmed warm (carrying rendering=True),
    # BEFORE it runs the (possibly ~minute-long) dock render. So the ack we
    # await here is a RECEIPT confirmation, not a render-complete confirmation.
    # Consequences for this return shape:
    #   * render_scope / node_count / render_mode are POST-RENDER facts the tab
    #     no longer knows at ack time, so they are legitimately ABSENT now
    #     (not a mid-rollout quirk). We forward them ONLY if present (a small
    #     push may still complete-and-echo within the window on some paths),
    #     but never depend on them. This is the SANCTIONED render_scope-echo
    #     drop for this push path -- the DOCK still adopts its render_scope
    #     internally, and the server never consumed the echo anyway (it only
    #     passed it through as tool output).
    #   * `rendering` is surfaced so the agent knows the dock is filling
    #     asynchronously (the human watches it fill) rather than assuming the
    #     render finished the instant this returned.
    if not isinstance(ack, dict):
        return {"success": False, "error": "Malformed apply_slice_in_dock reply."}
    result: dict[str, Any] = {
        "success": bool(ack.get("success")),
        "_source": "push_to_modal",
        "pushed_to_modal": bool(ack.get("success")),
        "sort_by": _sort_by,
        "sort_direction": _sort_dir,
    }
    # Receipt-ack semantics: the tab accepted the command and is rendering the
    # dock asynchronously. Absent (False) only on a synchronous fast-fail ack.
    if ack.get("rendering"):
        result["rendering"] = True
    if group_id:
        result["group_id"] = ack.get("group_id") or group_id
        result["group_name"] = ack.get("group_name") or (
            chosen.get("name") if isinstance(chosen, dict) else None
        )
    if resolved_root:
        result["root_uuid"] = resolved_root
    if _lightning is not None:
        result["lightning"] = _lpayload
    if isinstance(since, str) and since.strip():
        result["since"] = since.strip()
    if _descend_policy != "all":
        result["descend_policy"] = _descend_policy
    # POST-RENDER stats: forwarded best-effort ONLY if the tab happened to
    # include them (it no longer does for the async-render receipt-ack; see the
    # block comment above). Their absence is normal and expected now.
    if ack.get("node_count") is not None:
        result["node_count"] = ack.get("node_count")
    if ack.get("render_mode"):
        result["render_mode"] = ack.get("render_mode")
    # render_scope is likewise best-effort now (a post-render fact). Forward it
    # if a small/fast push still carried it; never require it. The server does
    # nothing with it but pass it through, so dropping it changes no behavior.
    if isinstance(ack.get("render_scope"), dict):
        result["render_scope"] = ack.get("render_scope")
    if not result["success"] and ack.get("error"):
        result["error"] = ack.get("error")
    return result


# @beacon[
#   id=slice-groups@_grace_resolve_spec_uuids,
#   slice_labels=f8-expand,nexus--glimpse-extension,nexus--md-preview,core-v1-keep,
#   kind=ast,
#   comment=UUID-hallucination HARDENING for a render_spec-driven GLIMPSE (the render_spec="modal"/blob path). Given a deserialized RenderProjectionSpec + the /nodes-export cache map, canonicalize EVERY UUID the spec carries -- root_uuid, focus.uuid, and EVERY focus.ancestor_path entry -- through the SHARED prefix-tolerant Layer-1 resolver resolve_uuid_like_node_handle (the exact machine SCRY / anchor / snippet callers use). Grace runs BEFORE the exact (uuid, ancestor_path, occurrence) focus match downstream, so it only CANONICALIZES a possibly-drifted string to its cache UUID; it NEVER loosens the occurrence-exact match itself (a canonicalized triple still resolves to exactly one occurrence via _resolve_focus_index_path). On the render_spec="modal" path the UUIDs are already server-canonical (near-no-op belt-and-suspenders); on the pasted-blob fallback path this is the real net against an agent-drifted UUID in the chain. A UUID that stays unresolved (no exact hit, no unique prefix) or is ambiguous is LEFT AS-IS (best-effort): a bad focus already fails safe to the whole document downstream, and a bad root_uuid surfaces its own cache-miss error in the dispatch that follows. Returns a NEW spec via with_overrides; the input spec (frozen) is never mutated. Pure; no I/O beyond reading the passed cache map.
# ]
def _grace_resolve_spec_uuids(
    spec: "RenderProjectionSpec",
    cache_by_id: dict[str, Any],
) -> "RenderProjectionSpec":
    """Prefix-tolerantly canonicalize every UUID a render_spec carries.

    Hardening for the ``render_spec``-driven GLIMPSE paths (the ``"modal"``
    query and the pasted-blob fallback). Canonicalizes ``root_uuid``,
    ``focus.uuid``, and every ``focus.ancestor_path`` entry through the SHARED
    :func:`resolve_uuid_like_node_handle` (the same prefix-grace SCRY / anchor
    / snippet callers use), so a possibly-drifted UUID string is repaired to
    its cache UUID BEFORE the downstream exact ``(uuid, ancestor_path,
    occurrence)`` focus resolution runs. It only CANONICALIZES; it never
    loosens the occurrence-exact match (a repaired triple still resolves to
    exactly one occurrence). A UUID that cannot be resolved (no exact hit, no
    unique prefix) or is ambiguous is left unchanged -- a bad focus fails safe
    to the whole document downstream, and a bad root_uuid surfaces its own
    cache-miss error in the dispatch that follows. Returns a NEW spec (the
    frozen input is never mutated).
    """
    from .client.api_client_nexus import resolve_uuid_like_node_handle

    def _canon(u: Any) -> Any:
        """Return the cache-canonical UUID for ``u``, else ``u`` unchanged."""
        s = str(u or "").strip()
        if not s:
            return u
        try:
            handle = resolve_uuid_like_node_handle(s, cache_by_id)
        except Exception:
            return u
        rid = handle.get("resolved_uuid") if isinstance(handle, dict) else None
        return str(rid) if rid else u

    changes: dict[str, Any] = {}

    # root_uuid (the projection scope: bare root or slice-override root).
    if isinstance(spec.root_uuid, str) and spec.root_uuid.strip():
        canon_root = _canon(spec.root_uuid)
        if canon_root != spec.root_uuid:
            changes["root_uuid"] = canon_root

    # focus: the target uuid(s) + EVERY ancestor_path entry. Re-run the ONE
    # canonicalizer (_canonicalize_focus) after repairing the strings so the
    # result is a clean, canonical focus dict (or None if it degrades).
    #
    # PHASE 1 MULTI-SELECT (ap:MULTISEL) BUGFIX: a mode='rows' focus carries NO
    # top-level uuid/ancestor_path -- its UUIDs live in focus.rows[].uuid /
    # focus.rows[].ancestor_path. The prior code built ONLY a single-row
    # {mode,uuid,ancestor_path,occurrence} shape and DROPPED the rows list
    # entirely, so a rows focus canonicalized to {mode:'rows'} with no rows ->
    # _canonicalize_focus degraded it to None -> the server rendered the WHOLE
    # base scope (the silent whole-tree fallback seen on render_spec="modal").
    # We now branch on the mode and grace EACH row's uuid + ancestor_path,
    # preserving the rows list so the multi-cover survives to the dispatch.
    focus = spec.focus
    if isinstance(focus, dict):
        _mode = str(focus.get("mode") or "row").strip().lower()
        if _mode == "rows":
            graced = {
                "mode": "rows",
                "rows": [
                    {
                        "uuid": _canon((row or {}).get("uuid")),
                        "ancestor_path": [
                            _canon(p) for p in ((row or {}).get("ancestor_path") or [])
                        ],
                        "occurrence": (row or {}).get("occurrence") or 0,
                    }
                    for row in (focus.get("rows") or [])
                    if isinstance(row, dict)
                ],
            }
        else:
            graced = {
                "mode": focus.get("mode") or "row",
                "uuid": _canon(focus.get("uuid")),
                "ancestor_path": [
                    _canon(p) for p in (focus.get("ancestor_path") or [])
                ],
                "occurrence": focus.get("occurrence") or 0,
            }
        changes["focus"] = _canonicalize_focus(graced)

    return spec.with_overrides(**changes) if changes else spec


# @beacon[
#   id=slice-groups@_glimpse_dispatch_spec,
#   slice_labels=f8-expand,nexus--glimpse-extension,nexus--md-preview,core-v1-keep,
#   kind=ast,
#   comment=Dispatch a resolved RenderProjectionSpec to the right cache-render helper by spec.kind -- the shared tail for BOTH render_spec-driven GLIMPSE paths (the "modal" WS query and the pasted-blob fallback). It routes the (slice|slice_override) cells to _glimpse_slice_group_from_cache (passing spec.group_id as slice_group, the resolved root as root_uuid_override for slice_override, and spec.focus) and the raw_root cell to _glimpse_root_uuid_from_cache (passing spec.root_uuid + spec.focus). The lightning_rod cell (ap:GLMPMODAL, v1) re-projects the FOURTH scope by reading spec.lightning['mode'] and calling the SAME _lightning_rod_from_cache projector a fresh lightning_rod() call uses (which itself re-dispatches render_symbols to _lightning_rod_render_symbols): the opaque lightning selection is passed through verbatim, so no new render path is introduced. Each mode keeps its own constraints (render_symbols Markdown-only + roots via its own selection.root_uuids; gather raw-text/root_only; since='curated' rejected inside the projector). A FOCUSED lightning modal read is loud-rejected in v1 (the lightning projector has no focus param yet -- threading focus down that path is a separable follow-up, not needed for the read-to-file use case). Every view knob (as_markdown / sort / since / headings_only / match_scope / descend_policy) is read off the spec, so the render is byte-identical to the equivalent explicit-arg GLIMPSE -- the whole point of routing through the ONE spec object. descend_policy='stop_at_child_anchors' is honored for the raw_root cell by building the anchor-boundary predicate here (the one config-read WS touch), exactly as the explicit-arg root_uuid path does.
# ]
async def _glimpse_dispatch_spec(
    spec: "RenderProjectionSpec",
    *,
    output_file: str | None,
    target_tab: str | None,
) -> dict:
    """Route a resolved render spec to the right cache-render helper by kind.

    The shared dispatch for both ``render_spec``-driven GLIMPSE paths. Reads
    every view/selection knob off the ONE spec so the render is byte-identical
    to the equivalent explicit-arg GLIMPSE.
    """
    _sort_by = spec.sort_by_internal()  # 'none' wire -> None internal
    _since = spec.since or None

    if spec.kind in ("slice", "slice_override"):
        # slice_override carries the override root in spec.root_uuid; a plain
        # slice has root_uuid=None (the group's stored root is used).
        _override = (
            spec.root_uuid
            if spec.kind == "slice_override" and isinstance(spec.root_uuid, str) and spec.root_uuid.strip()
            else None
        )
        return await _glimpse_slice_group_from_cache(
            slice_group=str(spec.group_id or ""),
            as_markdown=spec.as_markdown,
            output_file=output_file,
            sort_by=_sort_by,
            sort_direction=spec.sort_direction,
            target_tab=target_tab,
            headings_only=spec.headings_only,
            since=_since,
            root_uuid_override=_override,
            match_scope=spec.match_scope,
            descend_policy=spec.descend_policy,
            focus=spec.focus if isinstance(spec.focus, dict) else None,
        )

    if spec.kind == "raw_root":
        if not (isinstance(spec.root_uuid, str) and spec.root_uuid.strip()):
            return {
                "success": False,
                "error": (
                    "render_spec resolved to a raw-dump scope with no root_uuid; "
                    "the modal is not currently showing a cache-sourced render."
                ),
            }
        _boundary_predicate = None
        if spec.descend_policy == "stop_at_child_anchors":
            try:
                _anchor_tags, _gtags, _dparent, _reply = (
                    await _resolve_note_session_config(target_tab)
                )
            except Exception as e:  # noqa: BLE001
                return {
                    "success": False,
                    "error": (
                        "descend_policy='stop_at_child_anchors' needs the live "
                        f"anchor-tag config, which could not be read ({e})."
                    ),
                }
            _boundary_predicate = build_anchor_boundary_predicate(
                _anchor_tags,
                local_postfixes=_local_anchor_postfixes_from_reply(_reply),
            )
        return await _glimpse_root_uuid_from_cache(
            root_uuid=spec.root_uuid,
            as_markdown=spec.as_markdown,
            output_file=output_file,
            sort_by=_sort_by,
            sort_direction=spec.sort_direction,
            headings_only=spec.headings_only,
            since=_since,
            boundary_predicate=_boundary_predicate,
            focus=spec.focus if isinstance(spec.focus, dict) else None,
        )

    if spec.kind == "lightning_rod":
        # ap:GLMPMODAL (v1): re-project a Lightning Rod modal scope. The client
        # already stores/returns the full lightning spec (kind='lightning_rod'
        # + the opaque `lightning` selection), so this is purely a dispatch
        # addition -- route by selection.mode to the SAME projectors a fresh
        # lightning_rod() call uses. NO new render path.
        _sel = spec.lightning if isinstance(spec.lightning, dict) else None
        if not _sel:
            return {
                "success": False,
                "error": (
                    "render_spec resolved to a lightning_rod scope but carried no "
                    "`lightning` selection; the modal is not currently showing a "
                    "re-projectable Lightning Rod render."
                ),
            }
        # FOCUS not supported for a lightning modal read in v1 -- the Lightning
        # Rod projector has no focus param. Loud-reject rather than silently
        # drop the human's selection (threading focus is a separable follow-up).
        _lr_focus = spec.focus if isinstance(spec.focus, dict) else None
        _lr_focused = bool(
            _lr_focus
            and (
                str(_lr_focus.get("uuid") or "").strip()
                or [
                    r
                    for r in (_lr_focus.get("rows") or [])
                    if isinstance(r, dict) and (r or {}).get("uuid")
                ]
            )
        )
        if _lr_focused:
            return {
                "success": False,
                "error": (
                    "A FOCUSED (row-selected) Lightning Rod modal view cannot be "
                    "re-projected via render_spec in v1 (focus is not yet "
                    "supported for the Lightning Rod path). Clear the row "
                    "selection in the modal and retry to re-project the whole "
                    "Lightning Rod scope."
                ),
            }
        _lr_mode = str(_sel.get("mode") or "").strip().lower()
        _lr_root = spec.root_uuid if isinstance(spec.root_uuid, str) else ""
        _lr_match_scope = str(_sel.get("match_scope") or "name_and_note").strip().lower()
        if _lr_mode in ("gather", "render_tags", "render_search"):
            return await _lightning_rod_from_cache(
                mode=_lr_mode,
                root_uuid=_lr_root,
                tags=list(_sel.get("tags") or []) if _lr_mode == "render_tags" else None,
                query=str(_sel.get("query") or "") if _lr_mode == "render_search" else None,
                query_mode=str(_sel.get("query_mode") or "smart"),
                as_markdown=spec.as_markdown,
                output_file=output_file,
                sort_by=_sort_by,
                sort_direction=spec.sort_direction,
                headings_only=spec.headings_only,
                since=_since,
                match_scope=_lr_match_scope,
                descend_policy=spec.descend_policy,
            )
        if _lr_mode == "render_symbols":
            # render_symbols roots via its OWN selection.root_uuids (LCA), is
            # Markdown-only, and carries the resolution-report apparatus --
            # dispatch to its dedicated projector, NOT the single-root path.
            return await _lightning_rod_render_symbols(
                symbols=list(_sel.get("symbols") or []),
                root_uuids=list(_sel.get("root_uuids") or []),
                favor=str(_sel.get("favor") or "uuid"),
                as_markdown=spec.as_markdown,
                output_file=output_file,
                sort_by=_sort_by,
                sort_direction=spec.sort_direction,
                headings_only=spec.headings_only,
                since=_since,
            )
        return {
            "success": False,
            "error": (
                f"render_spec lightning_rod selection had an unrecognized mode "
                f"{_lr_mode!r}; expected gather / render_tags / render_search / "
                "render_symbols."
            ),
        }

    # Any unknown kind: not a re-projectable modal scope.
    return {
        "success": False,
        "error": (
            f"render_spec kind {spec.kind!r} cannot be re-projected as a GLIMPSE "
            "(only slice / slice_override / raw_root / lightning_rod scopes are "
            "supported here)."
        ),
    }


# @beacon[
#   id=slice-groups@_apply_modal_view_overrides_and_guard,
#   slice_labels=f8-expand,nexus--glimpse-extension,nexus--md-preview,core-v1-keep,
#   kind=ast,
#   comment=The AGENT-OVERRIDE seam for the render_spec-driven GLIMPSE paths (render_spec="modal" AND the pasted-blob fallback). Given the RESOLVED, tab-sourced (or pasted) RenderProjectionSpec and the agent's TRI-STATE view overrides (as_markdown / headings_only / sort_by / sort_direction / since; None = inherit what the modal is showing, a value = explicit override), it (1) merges the non-None overrides onto the spec via the SINGLE normalized mutator spec.with_view_overrides (which re-runs the ONE normalizer and preserves the resolved kind via kind_hint -- NOT raw with_overrides), then (2) runs the LOUD combination guards ONCE on the FINAL merged spec, where spec.focus and spec.kind are known. The two guards (Dan-decided): (A) a sort override (sort_by/sort_direction supplied) is REJECTED when spec.focus is present -- sorting a single focused option-Y row is ill-defined; the user re-roots the modal at that subtree instead; (B) a since override is REJECTED when spec.focus is present (a tail/window over the whole underlying scope intersected with a focused row is meaningless). Beyond focus, the standard since preconditions are enforced against the FINAL spec via the shared _classify_since_token: a window since requires a created/modified sort (inherited or overridden), and curated requires a slice/slice_override scope. Returns (spec, None) on success or (spec, error_dict) on a rejected combination. This is the ONLY place agent view overrides are applied to a render_spec spec, so both render_spec sub-paths share ONE override+guard implementation.
# ]
def _apply_modal_view_overrides_and_guard(
    spec: RenderProjectionSpec,
    *,
    as_markdown: bool | None,
    headings_only: bool | None,
    sort_by: str | None,
    sort_direction: str | None,
    since: str | None,
) -> tuple[RenderProjectionSpec, dict | None]:
    """Merge agent view overrides onto a resolved render_spec, then guard.

    The ONE override+guard seam shared by both ``render_spec`` sub-paths (the
    ``"modal"`` WS read and the pasted-blob fallback). Overrides are TRI-STATE
    (``None`` = inherit what the modal is showing; a value = explicit
    override). Merging goes through the single normalized mutator
    :meth:`RenderProjectionSpec.with_view_overrides` (re-normalizes, preserves
    the resolved ``kind``). The LOUD combination guards then run ONCE on the
    FINAL merged spec (where ``focus`` / ``kind`` are known):

      * a SORT override with a row ``focus`` present -> reject (sorting a
        single focused option-Y row is ill-defined; re-root the modal at that
        subtree to sort it).
      * a ``since`` override with a row ``focus`` present -> reject (a
        tail/window over the whole underlying scope intersected with a focused
        row is meaningless).
      * otherwise the standard ``since`` preconditions on the FINAL spec (via
        the shared :func:`_classify_since_token`): a window ``since`` needs a
        ``created``/``modified`` sort (inherited or overridden); ``curated``
        needs a slice / slice_override scope.

    Returns ``(final_spec, None)`` on success, or ``(spec, error_dict)`` on a
    rejected combination (the caller returns the error verbatim).
    """
    _sort_overridden = sort_by is not None or sort_direction is not None
    _since_overridden = since is not None

    # (A) + (B): a FOCUSED modal view (a clicked SINGLE row) cannot take a sort
    # or since OVERRIDE. An INHERITED sort/since (already on the tab's spec) is
    # fine -- it is literally what the modal is showing; only an agent-supplied
    # override is rejected here.
    #
    # PHASE 1 MULTI-SELECT (ap:MULTISEL) -- DELIBERATE: this guard is SINGLE-ROW
    # ONLY. A mode='rows' focus has no top-level 'uuid' (its rows live under a
    # 'rows' list), so _has_focus is False for it and a sort/since override is
    # ALLOWED. That is correct by design: the single-row rejection exists
    # because sorting a single option-Y row is ill-defined, but sorting /
    # windowing a MULTI-cover (a real subtree spanning several selections) is
    # perfectly well-defined -- exactly like sorting the whole document. Do NOT
    # 'fix' this to also reject a rows focus.
    _has_focus = isinstance(spec.focus, dict) and bool(spec.focus.get("uuid"))
    if _has_focus and _sort_overridden:
        return spec, {
            "success": False,
            "error": (
                "A sort override cannot be applied to a FOCUSED modal view (you "
                "have a row selected in the docked modal). Sorting a single "
                "option-Y row is ill-defined. To sort, re-root the modal at "
                "that subtree (grab its root UUID and push it as root_uuid / a "
                "slice-override root), then sort the whole re-rooted scope."
            ),
        }
    if _has_focus and _since_overridden:
        return spec, {
            "success": False,
            "error": (
                "A `since` override cannot be applied to a FOCUSED modal view "
                "(you have a row selected). A tail/window over the underlying "
                "scope intersected with a focused row is not meaningful. "
                "Re-root the modal at that subtree first, then apply `since`."
            ),
        }

    # Merge the non-None overrides through the SINGLE normalized mutator (it
    # re-normalizes and preserves the resolved kind via kind_hint).
    merged = spec.with_view_overrides(
        as_markdown=as_markdown,
        headings_only=headings_only,
        sort_by=sort_by,
        sort_direction=sort_direction,
        since=since,
    )

    # Standard `since` preconditions, enforced on the FINAL merged spec (so an
    # inherited-or-overridden sort and the resolved kind are both accounted
    # for). Reuse the ONE shared classifier -- no re-decided grammar here.
    _final_since = merged.since or None
    if _final_since is not None:
        _cls = _classify_since_token(_final_since)
        if _cls["error"]:
            return spec, {"success": False, "error": _cls["error"]}
        if _cls["requires_sort"] and merged.sort_by_internal() not in (
            "created",
            "modified",
        ):
            return spec, {
                "success": False,
                "error": (
                    "This `since` form needs an active created/modified sort. "
                    "Pass sort_by='created' (or 'modified') alongside it, or "
                    "apply `since` to a modal view that is already sorted."
                ),
            }
        if _cls["requires_slice_group"] and merged.kind not in (
            "slice",
            "slice_override",
        ):
            return spec, {
                "success": False,
                "error": (
                    "since='curated' requires a slice-group scope (the group's "
                    "tag set defines 'curated'); the docked modal is showing a "
                    "raw-dump / non-slice scope, which has no curation cursor."
                ),
            }

    return merged, None


# @beacon[
#   id=lightning-rod@_find_node_by_uuid_in_forest,
#   slice_labels=f8-expand,nexus--glimpse-extension,nexus--md-preview,
#   kind=ast,
#   comment=Pure pre-order DFS that returns the FIRST node in a forest whose id/uuid matches -- the CANONICAL (unsorted) node lookup for the Scoped Lightning Rod occurrence-exact re-root pre-step in _handle_render_lightning_dom_capture. After the sorted forest is pruned to a clicked occurrence and that occurrence's LEAF UUIDs are collected, this locates the clicked node's canonical node in the UNSORTED captured forest so its subtree can be rebuilt DE-MIRRORED (filtered to those leaf UUIDs via build_selected_subtree_from_forest). Relies on the v1 invariant that a Workflowy UUID appears AT MOST ONCE in the raw (unsorted) tree -- Workflowy 'mirrors' are explicitly UNSUPPORTED in v1 -- so 'the first match' IS 'the only match'. Returns None if not found. The UUID (not object identity) is the ONLY valid bridge between the sorted shadow-copy tree and the canonical tree.
# ]
def _find_node_by_uuid_in_forest(
    forest: list[dict] | None,
    want_uuid: str,
) -> dict | None:
    """Return the FIRST node in ``forest`` whose id/uuid == ``want_uuid``.

    A trivial pure pre-order DFS used by the Scoped Lightning Rod re-root
    pre-step to locate a clicked node's CANONICAL (unsorted) node in the
    captured DOM forest, so its subtree can be rebuilt de-mirrored. Relies on
    the v1 invariant that a Workflowy UUID appears at most once in the raw
    (unsorted) tree (Workflowy 'mirrors' are explicitly unsupported in v1), so
    'the first match' IS 'the only match'. Returns None if not found.
    """
    if not want_uuid:
        return None
    stack = list(forest or [])
    while stack:
        node = stack.pop()
        if not isinstance(node, dict):
            continue
        nid = str(node.get("id") or node.get("uuid") or "")
        if nid == want_uuid:
            return node
        kids = node.get("children") or []
        if isinstance(kids, list):
            stack.extend(kids)
    return None


# @beacon[
#   id=lightning-rod@_project_slice_base_tree_for_scoped_lightning,
#   slice_labels=f8-expand,nexus--glimpse-extension,nexus--md-preview,ra-websocket,
#   kind=ast,
#   comment=SLICE-BASE projection for a SLICE-FROZEN Scoped Lightning Rod (ap:LRHAND3 REMAINS item 1). Deserializes the client's durable base_render_spec (RenderProjectionSpec.from_render_spec_blob) and RE-PROJECTS that scope from the /nodes-export cache into a single render TREE, so _handle_render_lightning_dom_capture can then treat it EXACTLY like a DOM captured_tree (same re-root pre-step, same build_selected_subtree_from_forest filter, same _glimpse_dispatch_dom_capture compose). It REUSES the canonical funnels -- project_slice_final_subtree for a slice / slice_override scope (via the SAME nested get_slice_group_config Direction-A read the sibling _handle_render_slice_modal uses), and build_slice_subtree_from_cache(member_all=True) for a raw_root scope -- and NEVER inlines a new projection. Returns (tree, None) on success or (None, error_dict) on any failure (no tab, no group, empty group, cache miss), so the caller replies verbatim. A lightning_rod base is rejected (a prior Lightning render is already ephemeral and arrives as captured_tree, never as a durable base spec). The projected tree is a first-class EPHEMERAL dom_capture from the caller onward -- it is the one-way Option-B collapse of the slice, NEVER re-laundered into a durable spec.
# ]
async def _project_slice_base_tree_for_scoped_lightning(
    *,
    base_render_spec: dict[str, Any],
    endpoint_id: Any,
) -> tuple[dict | None, dict | None]:
    """Re-project a durable base_render_spec into ONE render tree (slice-base).

    The SLICE-FROZEN half of Scoped Lightning Rod. Returns ``(tree, None)`` on
    success or ``(None, error_dict)`` on failure; the caller replies the error
    verbatim. Reuses the canonical projection funnels (never inlines a new
    projection): ``project_slice_final_subtree`` for slice / slice_override,
    ``build_slice_subtree_from_cache(member_all=True)`` for raw_root. A
    ``lightning_rod`` base is rejected (a prior Lightning render is already
    ephemeral and would arrive as ``captured_tree``, not a durable base spec).
    """
    try:
        spec = RenderProjectionSpec.from_render_spec_blob(base_render_spec)
    except Exception as e:  # noqa: BLE001
        return None, {
            "success": False,
            "error": f"Scoped Lightning Rod could not parse the frozen slice's scope: {e}",
            "error_type": "scoped_lightning_bad_base_spec",
        }

    kind = getattr(spec, "kind", "") or ""
    if kind == "lightning_rod":
        # A prior Lightning render is ALREADY an ephemeral dom_capture; the
        # client sends its pinned forest as captured_tree, never as a durable
        # base spec. Reaching here means a mis-shaped frame.
        return None, {
            "success": False,
            "error": (
                "Scoped Lightning Rod cannot re-project a Lightning Rod base as a "
                "durable slice; a prior Lightning result is ephemeral and should "
                "be sent as its captured tree, not a base_render_spec."
            ),
            "error_type": "scoped_lightning_bad_base_spec",
        }

    client = get_client()
    match_scope = str(getattr(spec, "match_scope", "name_and_note") or "name_and_note")
    if match_scope not in ("name", "name_and_note"):
        match_scope = "name_and_note"

    # ----- RAW_ROOT base: a bare-root dump (member_all) of the spec root. -----
    # No slice config read needed; project the COMPLETE subtree exactly like the
    # raw-dump GLIMPSE, then hand it to the caller's forest filter.
    if kind == "raw_root":
        raw_root = str(getattr(spec, "root_uuid", "") or "").strip()
        if not raw_root:
            return None, {
                "success": False,
                "error": "Scoped Lightning Rod: the frozen raw-dump scope carried no root_uuid.",
                "error_type": "scoped_lightning_bad_base_spec",
            }
        try:
            all_nodes = client._get_nodes_export_cache_nodes() or []
            cache_by_id = {
                str(n["id"]): n for n in all_nodes if isinstance(n, dict) and n.get("id")
            }
            tree = build_slice_subtree_from_cache(
                cache_by_id, raw_root, [], member_all=True, match_scope=match_scope,
            )
        except Exception as e:  # noqa: BLE001
            return None, {
                "success": False,
                "error": f"Scoped Lightning Rod could not project the frozen raw-dump scope: {e}",
                "error_type": "scoped_lightning_projection_failed",
            }
        if not isinstance(tree, dict):
            return None, {
                "success": False,
                "error": (
                    "Scoped Lightning Rod: the frozen scope's root is no longer in "
                    "the nodes cache (it may have been edited/deleted). Refresh the "
                    "cache and re-apply, then retry."
                ),
                "error_type": "scoped_lightning_focus_stale",
            }
        return tree, None

    # ----- slice / slice_override base: reuse the SAME nested config read + the
    # SHARED project_slice_final_subtree funnel _handle_render_slice_modal uses.
    group_id = getattr(spec, "group_id", None)
    override_root = str(getattr(spec, "root_uuid", "") or "").strip()

    ws_conn, ws_queue = get_ws_connection()
    if not (ws_conn and ws_queue):
        return None, {
            "success": False,
            "error": (
                "No live Workflowy tab connected; cannot read slice-group config "
                "to re-project the frozen slice for a Scoped Lightning Rod."
            ),
        }
    try:
        reply = await client._ws_request_response(
            "get_slice_group_config",
            ws_connection=ws_conn,
            ws_queue=ws_queue,
            target_tab=str(endpoint_id) if endpoint_id else None,
            tab_optional=not bool(endpoint_id),
            timeout_s=15.0,
        )
    except Exception as e:  # noqa: BLE001
        return None, {
            "success": False,
            "error": f"Scoped Lightning Rod could not read slice-group config: {e}",
            "error_type": "scoped_lightning_config_read_failed",
        }

    groups = reply.get("expand_groups") or []
    active_group_id = reply.get("active_group")
    chosen: dict[str, Any] | None = None
    if isinstance(groups, list) and groups:
        if group_id:
            chosen = next(
                (g for g in groups if isinstance(g, dict) and g.get("id") == group_id),
                None,
            )
        if chosen is None and active_group_id:
            chosen = next(
                (g for g in groups if isinstance(g, dict) and g.get("id") == active_group_id),
                None,
            )
        if chosen is None:
            chosen = groups[0] if isinstance(groups[0], dict) else None
    if not isinstance(chosen, dict):
        return None, {
            "success": False,
            "error": "Scoped Lightning Rod: no slice group available to re-project the frozen slice.",
        }

    # The override root (slice_override) replaces the group's stored root as the
    # projection scope, exactly like the combined slice_group+root_uuid GLIMPSE.
    root_uuid = override_root or str(chosen.get("root_uuid") or "").strip()
    if not root_uuid:
        return None, {
            "success": False,
            "error": (
                f"Scoped Lightning Rod: slice group {chosen.get('name')!r} has no Root "
                "UUID, so its frozen slice cannot be re-projected."
            ),
            "group_id": chosen.get("id"),
            "group_name": chosen.get("name"),
        }
    prefixes = chosen.get("prefixes") or []
    active_prefixes = [str(p).lstrip("#").strip() for p in prefixes if str(p).strip()]
    if not active_prefixes:
        return None, {
            "success": False,
            "error": (
                f"Scoped Lightning Rod: slice group {chosen.get('name')!r} has no tag "
                "prefixes, so its frozen slice is empty."
            ),
            "group_id": chosen.get("id"),
            "group_name": chosen.get("name"),
        }

    auto_expand_postfix = str(reply.get("f8_postfix_auto_expand") or DEFAULT_AUTO_EXPAND_POSTFIX)
    suppress_postfix = str(reply.get("f8_postfix_suppress") or DEFAULT_SUPPRESS_POSTFIX)
    deprecated_postfix = str(reply.get("f8_postfix_deprecated") or DEFAULT_DEPRECATED_POSTFIX)
    global_never_expand = reply.get("f8_global_never_expand_tags")
    if not isinstance(global_never_expand, list):
        global_never_expand = []

    try:
        all_nodes = client._get_nodes_export_cache_nodes() or []
        cache_by_id = {
            str(n["id"]): n for n in all_nodes if isinstance(n, dict) and n.get("id")
        }
        final_subtree, _plan, _prune_meta = project_slice_final_subtree(
            cache_by_id,
            root_uuid,
            active_prefixes,
            auto_expand_postfix=auto_expand_postfix,
            suppress_postfix=suppress_postfix,
            deprecated_postfix=deprecated_postfix,
            global_never_expand_tags=global_never_expand,
            match_scope=match_scope,
        )
    except SliceProjectionInvariantError as e:
        return None, {
            "success": False,
            "error": f"Scoped Lightning Rod: slice projection invariant violated: {e}",
            "error_type": "slice_projection_invariant",
        }
    except Exception as e:  # noqa: BLE001
        return None, {
            "success": False,
            "error": f"Scoped Lightning Rod could not re-project the frozen slice: {e}",
            "error_type": "scoped_lightning_projection_failed",
        }

    if not isinstance(final_subtree, dict):
        return None, {
            "success": False,
            "error": (
                "Scoped Lightning Rod: the frozen slice's root is no longer in the "
                "nodes cache (it may have been edited/deleted). Refresh the cache "
                "and re-apply the slice, then retry."
            ),
            "error_type": "scoped_lightning_focus_stale",
        }
    return final_subtree, None


# @beacon[
#   id=lightning-rod@_handle_render_lightning_dom_capture,
#   slice_labels=f8-expand,nexus--glimpse-extension,nexus--md-preview,ra-websocket,
#   kind=ast,
#   comment=SCOPED LIGHTNING ROD over a FROZEN DOM view (ap:LRSCOPE, action=render_lightning_dom_capture). The DOM-frozen half of the Scoped toggle: the dock is showing an EPHEMERAL captured DOM forest and the user fired a Lightning Rod with [Scoped] ON, so the search is confined to that on-screen forest rather than walking the whole cache root. Reads the frame's captured_tree + opaque lightning selection {mode, tags?, query?, query_mode?, match_scope}; builds the SAME singular predicate the cache path uses (build_tag_predicate / build_search_predicate) and filters the forest via build_selected_subtree_from_forest; then composes through the EXISTING _glimpse_dispatch_dom_capture machinery via its pre_filter seam, so the artifact stays a first-class kind='dom_capture' (EPHEMERAL -- the client provenance adapter must never launder it into a durable RenderProjectionSpec). gather short-circuits to gather_tags_in_forest -> render_tags_outline (raw_text/root_only), the forest sibling of the cache gather seam. No cache walk, no slice config; render_symbols is NOT supported here (it is inherently a cache-resolution mode). Task-dispatched like the sibling modal handlers. A malformed query fails LOUD (lightning_rod_query_error); an empty match renders an empty dom_capture document (valid 'no matches'), never an error.
# ]
async def _handle_render_lightning_dom_capture(data: dict[str, Any], websocket) -> None:
    """Scoped Lightning Rod over the dock's frozen DOM captured forest.

    Confines a Lightning Rod (gather / render_tags / render_search) to the
    EPHEMERAL captured tree the dock pinned at freeze, instead of walking the
    whole /nodes-export cache from a root. Filters the forest with the SAME
    singular predicates the cache path uses and composes through the EXISTING
    ``_glimpse_dispatch_dom_capture`` path (kind='dom_capture'), so the result
    is a first-class ephemeral artifact -- never laundered into a durable spec.
    """
    request_id = data.get("request_id")

    async def _reply(payload: dict[str, Any]) -> None:
        payload.setdefault("action", "render_lightning_dom_capture_result")
        if request_id is not None:
            payload["request_id"] = request_id
        try:
            await websocket.send(json.dumps(payload))
        except Exception:
            pass

    if request_id is None:
        log_event(
            "render_lightning_dom_capture received with no request_id; dropping.",
            "WS_HANDLER",
        )
        return

    endpoint_id = data.get("endpoint_id")

    try:
        # ================================================================
        # SOURCE-SHAPE FORK (ap:LRHAND3 REMAINS item 1 -- the slice-base
        # branch). EXACTLY ONE of two source shapes arrives on the frame:
        #   * captured_tree  -> DOM-FROZEN Scoped: the dock pinned an
        #     EPHEMERAL captured DOM forest; filter it directly.
        #   * base_render_spec (+ was_slice) -> SLICE-FROZEN Scoped: the dock
        #     is showing a DURABLE cache slice; we RE-PROJECT that slice from
        #     the cache via the ONE shared funnel (project_slice_final_subtree)
        #     into a TREE, then treat that projected tree EXACTLY like a
        #     captured_tree from here on -- SAME re-root pre-step, SAME
        #     build_selected_subtree_from_forest filter, SAME
        #     _glimpse_dispatch_dom_capture compose. The ONLY difference is the
        #     tree's SOURCE (cache projection vs pinned DOM) + the was_slice
        #     flag that drives the client's 'you collapsed the slice into an
        #     ephemeral view' yellow bar. This is the Option-B one-way
        #     ephemeral collapse for a slice too (NOT Option A / a durable
        #     composite scope -- reaffirmed by Dan + GPT-5.5): the durable
        #     slice still exists; the user re-Applies it to return to the
        #     curate-and-refresh loop.
        # A slice-base projection is a first-class EPHEMERAL dom_capture from
        # here on; it is NEVER laundered back into a durable RenderProjectionSpec
        # (the client crack-closer keeps it ephemeral).
        # ================================================================
        captured_tree = data.get("captured_tree")
        base_render_spec = data.get("base_render_spec")
        was_slice = bool(data.get("was_slice"))
        if not isinstance(captured_tree, dict) and isinstance(base_render_spec, dict):
            _proj_tree, _proj_err = await _project_slice_base_tree_for_scoped_lightning(
                base_render_spec=base_render_spec,
                endpoint_id=endpoint_id,
            )
            if _proj_err is not None:
                await _reply(_proj_err)
                return
            captured_tree = _proj_tree
            was_slice = True
        if not isinstance(captured_tree, dict):
            await _reply({
                "success": False,
                "error": (
                    "Scoped Lightning Rod needs a frozen DOM captured tree or a "
                    "base_render_spec (a frozen slice), but neither was sent. "
                    "Freeze the dock first, then retry."
                ),
            })
            return

        lightning_req = data.get("lightning")
        if not isinstance(lightning_req, dict):
            await _reply({
                "success": False,
                "error": "Scoped Lightning Rod frame carried no `lightning` selection.",
            })
            return

        mode = str(lightning_req.get("mode") or "").strip().lower()
        # render_symbols is a cache-RESOLUTION mode (symbol->UUID over the whole
        # vault); it has no meaning confined to a captured DOM forest.
        if mode not in ("gather", "render_tags", "render_search"):
            await _reply({
                "success": False,
                "error": (
                    f"Scoped Lightning Rod mode {mode!r} is not supported over a "
                    "frozen DOM view; use 'gather', 'render_tags', or "
                    "'render_search' (render_symbols is a cache-only mode)."
                ),
            })
            return

        match_scope = str(lightning_req.get("match_scope") or "name_and_note").strip().lower()
        if match_scope not in ("name", "name_and_note"):
            match_scope = "name_and_note"

        # View knobs (the dock's current per-tab state, forwarded on the frame).
        as_markdown = bool(data.get("as_markdown", True))
        headings_only = bool(data.get("headings_only"))
        _raw_sort = data.get("sort_by")
        sort_by = str(_raw_sort).strip().lower() if _raw_sort else None
        if sort_by not in ("created", "modified"):
            sort_by = None
        sort_direction = str(data.get("sort_direction") or "asc").strip().lower()
        if sort_direction not in ("asc", "desc"):
            sort_direction = "asc"
        _raw_since = data.get("since")
        since = str(_raw_since).strip() if _raw_since else ""
        # Row focus (occurrence-exact) -- optional; when the dock has a row
        # selected and Scoped is on, the selection domain is that row's subtree.
        focus = data.get("focus") if isinstance(data.get("focus"), dict) else None

        # ---- Build the singular predicate for the FILTER modes. gather has NO
        # predicate (it harvests tags, it does not admit/reject nodes), so it is
        # handled AFTER the domain re-root below -- NOT as an early short-circuit
        # over the raw captured_tree. This is the crack fix (ap:LRHAND3 audit):
        # ALL THREE modes now share the ONE source-fork + ONE domain re-root, so
        # a selected-row Scoped gather surveys EXACTLY the row's subtree (the
        # original use case that motivated this whole feature), symmetrically
        # with render_tags / render_search. member_predicate stays None for
        # gather; selection_echo is set per mode for the render_scope echo.
        member_predicate = None
        if mode == "render_tags":
            tags = [str(t) for t in (lightning_req.get("tags") or []) if str(t).strip()]
            if not tags:
                await _reply({
                    "success": False,
                    "error": "render_tags requires a non-empty `tags` list.",
                })
                return
            member_predicate = build_tag_predicate(tags, match_scope=match_scope)
            selection_echo = {
                "mode": "render_tags",
                "tags": tags,
                "match_scope": match_scope,
            }
        elif mode == "render_search":
            query = str(lightning_req.get("query") or "")
            query_mode = str(lightning_req.get("query_mode") or "smart").strip().lower()
            if not query.strip():
                await _reply({
                    "success": False,
                    "error": "render_search requires a non-empty `query` string.",
                })
                return
            try:
                member_predicate = build_search_predicate(
                    query, query_mode=query_mode, match_scope=match_scope
                )
            except LightningRodQueryError as e:
                await _reply({
                    "success": False,
                    "error": str(e),
                    "error_type": "lightning_rod_query_error",
                })
                return
            selection_echo = {
                "mode": "render_search",
                "query": query,
                "query_mode": query_mode,
                "match_scope": match_scope,
            }
        else:  # gather -- no predicate; the domain-scoped tag harvest runs below.
            selection_echo = {"mode": "gather", "match_scope": match_scope}

        # ---- Normalize the captured/projected payload to ONE nested root. The
        # domain re-root pre-step below (occurrence-exact, if a row is selected)
        # then narrows it to the clicked row's subtree; the mode-specific
        # operation (gather harvest OR predicate filter) runs on _domain_root.
        # An empty result is a VALID 'no matches' (render an empty doc), never
        # an error.
        client = get_client()
        _root = client._normalize_modal_visible_tree(captured_tree)
        if not isinstance(_root, dict):
            await _reply({
                "success": False,
                "error": (
                    "The frozen DOM view's captured tree was empty/malformed. "
                    "Re-freeze the dock and retry."
                ),
            })
            return

        # ===================================================================
        # DOMAIN RE-ROOT PRE-STEP (ap:LRHAND2 item 2a + the occurrence-exact
        # nested-mirror ruling, Opus 4.8 + GPT-5.5 + Dan).
        # ===================================================================
        # `focus` (a clicked row triple) has TWO distinct consumers; here we
        # use ONLY consumer #2 -- DOMAIN NARROWING (re-root) -- never consumer
        # #1 (render-focus). When a row is selected, the Scoped domain is that
        # row's occurrence-exact subtree; we prune to it BEFORE filtering and
        # then dispatch with focus=None (the re-rooted tree renders whole).
        #
        # THE OCCURRENCE-INDEX TRANSITION (the subtle part). occurrence numbers
        # are RELATIVE to the sorted forest the user is looking at, so we must
        # resolve the click against the SORTED forest. But a single occurrence
        # of a straddled ancestor carries only the LEAF-SUBSET of that
        # chronological cluster, and its subtree may ITSELF contain internal
        # mirrors (duplicate intermediate ancestors) from the same sort. We
        # must NOT hand that mirrored subtree forward (the dispatch tail
        # re-sorts, which would double-merge). So:
        #   1. sort the captured forest (so the click resolves to what's shown);
        #   2. resolve the occurrence-exact _index_path + round-trip-check;
        #   3. prune to that occurrence's subtree (its exact leaf-subset, each
        #      leaf once, possibly internally mirrored);
        #   4. collect that subtree's leaf UUIDs (the UUID is the ONLY valid
        #      bridge across the shadow-copy boundary -- object identity does
        #      NOT survive the sort's shadow rebuild; and v1 forbids Workflowy
        #      mirrors, so a leaf UUID is unique);
        #   5. rebuild a CLEAN, un-mirrored, canonical subtree by filtering the
        #      UNSORTED canonical N-subtree to those leaf UUIDs via the ONE
        #      selection primitive build_selected_subtree_from_forest.
        # The result is a plain single-rooted tree; occurrence indices are then
        # recomputed CANONICALLY for the new root by the dispatch tail's
        # _iter_markdown_focus_rows. No occurrence number crosses the re-root
        # boundary -- that statelessness IS the clean transition. Uses only
        # existing pipeline primitives (no new selection/rebuild logic).
        _domain_root = _root
        if focus and isinstance(focus, dict) and focus.get("uuid"):
            _f_uuid = str(focus.get("uuid") or "")
            _f_anc = [str(p) for p in (focus.get("ancestor_path") or []) if p]
            try:
                _f_occ = int(focus.get("occurrence") or 0)
            except (TypeError, ValueError):
                _f_occ = 0

            # (1) Sort the captured forest so the clicked occurrence resolves
            # against the order the user actually sees. No sort active -> the
            # captured forest is already canonical (no mirrors) and this is a
            # cheap identity passthrough.
            _sorted_domain = [_root]
            if sort_by in ("created", "modified"):
                try:
                    _cache_for_sort = client._modal_cache_nodes_by_id() or {}
                except Exception:
                    _cache_for_sort = {}
                _reord = client._reorder_tree_by_timestamp(
                    [_root], sort_by=sort_by, direction=sort_direction,
                    cache_by_id=_cache_for_sort,
                )
                if _reord:
                    _sorted_domain = _reord

            # (2) Resolve the occurrence-exact index_path + round-trip verify.
            _idx_path = client._resolve_focus_index_path(
                _sorted_domain, uuid=_f_uuid, ancestor_path=_f_anc, occurrence=_f_occ,
            )
            _landed = client._node_uuid_at_index_path(_sorted_domain, _idx_path)
            if not _idx_path or _landed != _f_uuid:
                # Exact-or-stale: the click no longer resolves against the
                # captured tree (a stale row). Fail loud + actionable rather
                # than silently filtering the wrong domain.
                await _reply({
                    "success": False,
                    "error": (
                        "The selected row no longer matches the frozen view "
                        "(it may be stale). Re-freeze the dock / re-select the "
                        "row, then retry the Scoped Lightning Rod."
                    ),
                    "error_type": "scoped_lightning_focus_stale",
                })
                return

            # (3) Isolate that occurrence's subtree via the JOB-B primitive
            # (Phase 0.5 Step 10, ap:EXECLDG section 6). clone_subtree_at_index_path
            # returns ONLY the landed occurrence's full subtree (notes intact,
            # NO breadcrumb ancestors) -- exactly what a domain re-root wants,
            # as opposed to JOB A (the render-focus option-Y projection, which
            # KEEPS the modal-root->N breadcrumb). Job A now lives in the shared
            # materializer (materialize_from_document_forest ->
            # _focused_render_forest_with_origin); the old standalone Job-A
            # helper _prune_forest_to_focus_index_path was deleted in Step 12a,
            # and the composer's own in-walk focus pruning in Step 12b sub-commit
            # 3b -- so Job A and Job B are now fully separate surfaces. The
            # breadcrumb ancestors were never leaves, so this is
            # behavior-preserving for the step-4 leaf collection below; it just
            # stops fabricating a breadcrumb Job B immediately discards.
            _occ_subtree = client.clone_subtree_at_index_path(_sorted_domain, _idx_path)
            if not isinstance(_occ_subtree, dict):
                await _reply({
                    "success": False,
                    "error": (
                        "Failed to re-root the frozen view at the selected row. "
                        "Re-select the row and retry."
                    ),
                    "error_type": "scoped_lightning_focus_stale",
                })
                return

            # (4) Collect the occurrence's LEAF UUIDs (the cross-tree bridge).
            _leaf_uuids: set[str] = set()
            for _branch in _collect_leaf_branches([_occ_subtree]):
                if _branch:
                    _lid = str(_branch[-1][0] or "")
                    if _lid:
                        _leaf_uuids.add(_lid)

            # (5) Rebuild a CLEAN canonical subtree: locate N's UNSORTED
            # canonical node by uuid, then filter it to the occurrence's leaf
            # UUIDs via the ONE selection primitive (minimal connective subtree
            # of exactly those leaves -- de-mirrored by construction, since the
            # unsorted captured forest has no mirrors and v1 forbids Workflowy
            # mirrors so a uuid is unique). If N carries NO leaves (it was
            # itself the clicked leaf), the pruned root already IS the canonical
            # single node -> use it directly.
            _canon_n = _find_node_by_uuid_in_forest([_root], _f_uuid)
            if not isinstance(_canon_n, dict):
                # N's uuid is not in the unsorted captured forest -- impossible
                # for a real click, so treat as stale rather than guess.
                await _reply({
                    "success": False,
                    "error": (
                        "The selected row's node was not found in the frozen "
                        "captured tree (stale). Re-freeze and retry."
                    ),
                    "error_type": "scoped_lightning_focus_stale",
                })
                return
            if not _leaf_uuids:
                # N is itself a leaf occurrence: the canonical node alone is the
                # domain (drop its children -- an occurrence with no leaves
                # under it in this cluster narrows to just N).
                _domain_root = dict(_canon_n)
                _domain_root["children"] = []
            else:
                _leaf_pred = (
                    lambda n, _wanted=_leaf_uuids: str(
                        (n or {}).get("id") or (n or {}).get("uuid") or ""
                    ) in _wanted
                )
                _rebuilt = build_selected_subtree_from_forest([_canon_n], _leaf_pred)
                # The canonical N-subtree is single-rooted (uuid-unique, no
                # mirrors), so filtering it yields 0 or 1 root. 0 => the leaves
                # vanished (stale); 1 => the clean re-rooted domain.
                _rebuilt_root = (_rebuilt or [None])[0] if isinstance(_rebuilt, list) else None
                if not isinstance(_rebuilt_root, dict):
                    _domain_root = dict(_canon_n)
                    _domain_root["children"] = []
                else:
                    _domain_root = _rebuilt_root

        # ---- GATHER (over the DOMAIN, not the raw artifact). gather has no
        # predicate: it harvests the tag SET of the (possibly row-re-rooted)
        # domain and returns a raw_text tag-outline, the forest sibling of the
        # cache gather seam. Running it HERE -- after the ONE source-fork + ONE
        # domain re-root every mode shares -- is the crack fix: a selected-row
        # Scoped gather surveys EXACTLY that row's subtree (the motivating use
        # case), symmetric with render_tags / render_search. No node-tree filter,
        # no _glimpse_dispatch_dom_capture (a gather composes no node tree).
        if mode == "gather":
            gathered = gather_tags_in_forest([_domain_root], match_scope=match_scope)
            outline = render_tags_outline(gathered)
            _gather_scope = {
                "kind": "dom_capture",
                "durable_scope": False,
                "content_reproducible_if_saved": True,
                "live_gui_sync_supported": False,
                "live_gui_sync_skipped_reason": "dom_capture",
                "root_uuid": str(
                    (_domain_root or {}).get("id")
                    or (_domain_root or {}).get("uuid")
                    or data.get("root_uuid")
                    or ""
                ),
                "sort_by": "none",
                "sort_direction": "asc",
                "since": "",
                "headings_only": False,
                "content_format": "raw_text",
                "tree_mode": "root_only",
                "focus": None,
                "selection": selection_echo,
            }
            # SYNTHETIC SCOPE-ROOT ROW (consistency with the Global gather cell
            # in _handle_render_slice_modal). A gather has no node tree, but
            # emitting the ONE domain-root row (tree_mode='root_only') means the
            # top-half list shows the scope you gathered under -- rather than a
            # confusing BLANK pane -- exactly as the Global ⚡ Gather does. It is
            # a single non-descending row (root_only), so no navigation/identity
            # edge case: clicking it just re-paints the same raw_text outline.
            _dr = _domain_root or {}
            _dr_id = str(_dr.get("id") or _dr.get("uuid") or "")
            try:
                _dr_name = client._strip_workflowy_dom_markup_for_preview(
                    str(_dr.get("name") or "")
                )
            except Exception:
                _dr_name = str(_dr.get("name") or "")
            _gather_rows = (
                [{
                    "uuid": _dr_id,
                    "depth": 0,
                    "name": _dr_name or _dr_id,
                    "ancestor_path": [],
                    "occurrence": 0,
                }]
                if _dr_id else []
            )
            await _reply({
                "success": True,
                "markdown": outline,
                "render_scope": _gather_scope,
                "rows": _gather_rows,
                "cache_sourced": False,
                "truncated": False,
                "tags": gathered,
                "tag_count": len(gathered),
                "node_count": 1,
                # was_slice drives the client's 'you collapsed the slice into an
                # ephemeral view' yellow bar; threaded through EVERY reply shape.
                "was_slice": was_slice,
            })
            return

        # Filter the (possibly re-rooted) domain with the SAME singular
        # predicate the cache path uses, via the pure forest primitive.
        filtered_forest = build_selected_subtree_from_forest([_domain_root], member_predicate)

        # ---- SINGLE-REAL-ROOT INVARIANT (ap:LRHAND2 CORRECTION #1, hardened).
        # Every root in this application is EXACTLY ONE real, non-empty UUID --
        # slice-group root, DOM-modal root, and this scoped-Lightning artifact
        # alike. A modal artifact is only ever entered by CLICKING one real
        # node (Workflowy's phantom 'home' is not clickable and is not a node),
        # and this filter's input is that single captured root, so:
        #   * 0 roots            -> VALID empty result ('no matches'); we render
        #                           an explicit empty dom_capture document below
        #                           (NEVER an error).
        #   * exactly 1 real root -> the only valid tree result.
        #   * >1 roots OR an empty-id ('' / phantom-home) root -> IMPOSSIBLE by
        #                           construction; it can only mean an upstream
        #                           bug (or a future invasive multi-select UI
        #                           that we deliberately do NOT support in v1)
        #                           -> RAISE LOUDLY, never smooth it over.
        # We must NEVER manufacture the phantom-empty-id 'home' container (the
        # old soft-wrap did exactly that and failed SILENTLY, because the
        # composer treats an empty-id node as a transparent sentinel). Empty-
        # UUID-as-home is a deliberate v1 non-goal at EVERY layer.
        # (compute_lca_from_cache remains the DOCUMENTED answer if a future v2
        # ever legitimately produces multiple roots -- reaching it HERE is the
        # bug, so it is intentionally NOT wired into this path.)
        if len(filtered_forest) > 1:
            raise SliceProjectionInvariantError(
                "Scoped Lightning Rod produced a multi-root forest "
                f"({len(filtered_forest)} roots) from a single captured modal "
                "root. This is impossible by construction (a modal artifact is "
                "always single-rooted) and indicates an upstream bug."
            )
        _filtered_payload = None
        if len(filtered_forest) == 1:
            _only = filtered_forest[0]
            _only_id = str((_only or {}).get("id") or (_only or {}).get("uuid") or "").strip()
            if not _only_id:
                raise SliceProjectionInvariantError(
                    "Scoped Lightning Rod produced a root with an empty UUID "
                    "(the phantom Workflowy 'home' node). An empty-id root is "
                    "never a valid render root at any layer; this indicates an "
                    "upstream bug."
                )
            _filtered_payload = _only

        # ---- 0 roots = VALID empty match (the filter matched nothing). This
        # is NOT an error and must NOT be dispatched to
        # _glimpse_dispatch_dom_capture (whose _normalize_modal_visible_tree
        # guard would (correctly) reject a None tree as malformed). Emit an
        # explicit empty dom_capture document + an empty filtered_forest so the
        # client re-pins an (empty) frozen view and a subsequent Scoped run
        # over it is a clean no-op rather than an error.
        if _filtered_payload is None:
            _empty_scope = {
                "kind": "dom_capture",
                "durable_scope": False,
                "content_reproducible_if_saved": True,
                "live_gui_sync_supported": False,
                "live_gui_sync_skipped_reason": "dom_capture",
                "root_uuid": str(data.get("root_uuid") or ""),
                "sort_by": "none",
                "sort_direction": "asc",
                "since": "",
                "headings_only": bool(headings_only),
                "content_format": "markdown",
                "tree_mode": "render_tree",
                "focus": None,
                "selection": selection_echo,
            }
            await _reply({
                "success": True,
                "markdown": "",
                "render_scope": _empty_scope,
                "filtered_forest": [],
                "rows": [],
                "cache_sourced": False,
                "truncated": False,
                "node_count": 0,
                # A slice-base Scoped run that matched nothing STILL collapsed
                # the durable slice into an ephemeral empty view, so the yellow
                # bar must still fire -- thread was_slice on the empty path too.
                "was_slice": was_slice,
            })
            return

        # focus=None: the `focus` row triple was FULLY CONSUMED by the domain
        # re-root pre-step above (it narrowed the domain to the clicked
        # occurrence's canonical leaf-subset). The re-rooted tree renders WHOLE,
        # so we must NOT also pass focus as render-focus here -- that would
        # double-apply it AND fail dispatch's exact-or-error focus resolver
        # against the now-narrowed tree. (ap:LRHAND2: the two focus consumers
        # are never conflated.)
        result = await _glimpse_dispatch_dom_capture(
            captured_tree=_filtered_payload,
            root_uuid_hint=str(data.get("root_uuid") or ""),
            focus=None,
            as_markdown=as_markdown,
            headings_only=headings_only,
            sort_by=sort_by,
            sort_direction=sort_direction,
            since=(since or None),
            output_file=None,
            lightning_selection_echo=selection_echo,
        )
        if not result.get("success"):
            await _reply(result)
            return

        # ---- Rows for the navigable top-half list: use the rows dispatch
        # built from the SAME final (sorted + since-pruned) forest it composed,
        # so the top-half list and the bottom render can NEVER disagree on
        # occurrence order. (Do NOT rebuild from the pre-sort filtered_forest --
        # that was the seam that could drift under an active sort.)
        rows = result.get("rows")
        if not isinstance(rows, list):
            rows = []

        _md = result.get("preview_markdown")
        await _reply({
            "success": True,
            "markdown": _md if isinstance(_md, str) else "",
            "preview_tree": result.get("preview_tree"),
            "render_scope": result.get("render_scope"),
            # The FILTERED forest, so the client re-pins it as the dock's frozen
            # DOM captured tree (Lightning-within-Lightning = wholesale forest
            # replacement; the next Scoped run filters THIS result).
            "filtered_forest": filtered_forest,
            "rows": rows,
            "cache_sourced": False,
            "truncated": False,
            "node_count": result.get("node_count", 0),
            "since_applied": result.get("since_applied"),
            "empty_window": bool(result.get("empty_window", False)),
            # was_slice -> the client paints the 'collapsed the slice into an
            # ephemeral frozen view; re-apply to curate-and-refresh' yellow bar.
            "was_slice": was_slice,
        })
    except Exception as e:  # noqa: BLE001
        import traceback as _tb
        _etype = type(e).__name__
        log_event(
            f"render_lightning_dom_capture handler error [{_etype}]: {str(e)!r}\n"
            + _tb.format_exc(),
            "WS_HANDLER",
        )
        await _reply({
            "success": False,
            "error": str(e) or f"{_etype} (no message)",
            "error_type": _etype,
        })


# @beacon[
#   id=slice-groups@_glimpse_dispatch_dom_capture,
#   slice_labels=f8-expand,nexus--glimpse-extension,nexus--md-preview,core-v1-keep,
#   kind=ast,
#   comment=The DOM-FROZEN sibling of _glimpse_dispatch_spec for render_spec="modal" (the audited DOM-frozen plan, ap:RVK9TX). It does NOT go through the cache-projection universal path (RenderProjectionSpec -> _glimpse_dispatch_spec -> _glimpse_*_from_cache), because the DOM-frozen case is a DIFFERENT SOURCE AXIS: an EPHEMERAL captured tree the tab pinned at freeze, not a durable /nodes-export scope. Instead it composes EXACTLY that captured tree through the SAME shared composer + row-identity + focus primitives the cache path uses: _normalize_modal_visible_tree coerces the {root,children} payload to one nested forest; _reorder_tree_by_timestamp applies an optional created/modified sort; _apply_since_to_forest applies an optional since window/item-count (curated is rejected -- no slice tag set); focus is EXACT-OR-ERROR (mod #6: an unresolvable {uuid,ancestor_path,occurrence} triple returns a loud stale/focus error, NOT the lenient whole-document fallback the cache tail uses); it mints a canonical row focus and routes through the ONE shared materializer (materialize_from_document_forest) -- markdown mode feeds the materializer's note-preserving render_forest + render-forest-keyed RenderPolicy to the FOCUS-AGNOSTIC _build_markdown_preview_from_tree (no focus_* params), and full/UUID mode is supported ONLY with headings_only=True (mod #5 -- same materializer render_forest into the EXISTING _annotate_preview_ids_and_build_tree serializer; as_markdown=False without headings_only is rejected). (Step 8 routed the markdown branch through the materializer; Step 12a deleted the old _prune_forest_to_focus_index_path helper and Step 12b sub-commit 3b the composer's own focus_* params.) The render_scope echo is HONEST (mod #7): kind='dom_capture', durable_scope=False, content_reproducible_if_saved=True, live_gui_sync_supported=False -- it NEVER masquerades as raw_root/slice, so no future code thinks it can Refresh/re-apply this by scope. The RenderProjectionSpec dataclass is DELIBERATELY untouched (guardrail): the captured tree never becomes a spec field.
# ]
async def _glimpse_dispatch_dom_capture(
    *,
    captured_tree: dict | None,
    root_uuid_hint: str,
    focus: dict | None,
    as_markdown: bool,
    headings_only: bool,
    sort_by: str | None,
    sort_direction: str,
    since: str | None,
    output_file: str | None,
    lightning_selection_echo: dict | None = None,
) -> dict:
    """Compose the pinned DOM-frozen captured tree for render_spec="modal".

    The DOM-capture branch of the modal read. Composes the EPHEMERAL captured
    tree (an input, not a durable cache scope) through the SAME composer/
    focus/row-identity primitives the cache path uses, with two deliberate
    departures from the lenient cache tail: focus is EXACT-OR-ERROR (mod #6),
    and the render_scope echo is honest ``kind='dom_capture'`` (mod #7).

    ``lightning_selection_echo`` (SCOPED LIGHTNING ROD, ap:LRSCOPE): the opaque
    lightning selection dict to fold into the honest ``kind='dom_capture'``
    render_scope, so a Scoped Lightning render over a frozen DOM view stays a
    first-class EPHEMERAL ``dom_capture`` artifact (the client must NEVER
    launder it into a durable RenderProjectionSpec) while still letting the
    client repaint the ribbon from the selection. The Scoped handler
    (:func:`_handle_render_lightning_dom_capture`) filters the captured forest
    with the pure forest primitive FIRST and passes the already-filtered tree
    here, so this function stays a single 'compose this forest' path. None for
    a plain render_spec="modal" read.
    """
    client = get_client()

    # ---- Normalize the captured payload into ONE nested forest -------------
    root = client._normalize_modal_visible_tree(captured_tree)
    if not isinstance(root, dict):
        return {
            "success": False,
            "error": (
                "The docked modal reported a frozen DOM view but its captured "
                "tree was empty/malformed. Re-freeze the dock and retry "
                'render_spec="modal".'
            ),
        }

    # ---- Output-format guard (mod #5): full/UUID mode is v1-supported ONLY
    # with headings_only=True (the {UUID<->title} harvest). The captured DOM
    # tree carries uuid+name+children, so headings-only full mode has ZERO
    # cache-only-field fidelity gap; a full BODY dump would, so reject it.
    if not as_markdown and not headings_only:
        return {
            "success": False,
            "error": (
                "Full/UUID mode on a DOM-frozen modal view is supported ONLY "
                "with headings_only=True (the compact {UUID <-> title} handle "
                "harvest). Pass headings_only=True, or use as_markdown=True."
            ),
        }

    # ---- Cache map (best-effort) for the zoom-proof regime seed + sort keys.
    # A DOM-capture render does NOT require the cache (the tree is self-
    # contained), but createdAt/modifiedAt (for sort) and the root regime seed
    # come from it when available. Missing cache => no sort keys / plain regime
    # (fail-soft), never an error.
    try:
        cache_by_id = client._modal_cache_nodes_by_id() or {}
    except Exception:
        cache_by_id = {}

    forest: list[dict] = [root]

    def _node_count(node: dict) -> int:
        n = 1
        for ch in node.get("children") or []:
            if isinstance(ch, dict):
                n += _node_count(ch)
        return n

    def _depth(node: dict, d: int = 1) -> int:
        kids = [c for c in (node.get("children") or []) if isinstance(c, dict)]
        return d if not kids else max(_depth(c, d + 1) for c in kids)

    node_count = _node_count(root)
    depth = _depth(root)

    _sort_by = sort_by if sort_by in ("created", "modified") else None
    _sort_dir = sort_direction if sort_direction in ("asc", "desc") else "asc"

    # ---- Optional timestamp sort (same pre-pass as the cache tail) ---------
    _sorted_nodes = forest
    if _sort_by in ("created", "modified"):
        _reordered = client._reorder_tree_by_timestamp(
            forest, sort_by=_sort_by, direction=_sort_dir, cache_by_id=cache_by_id
        )
        if _reordered:
            _sorted_nodes = _reordered

    # ---- Optional `since` (window / item-count; curated is rejected here as
    # a DOM capture has no slice tag set to define 'curated'). Delegated to the
    # ONE shared orchestrator so the grammar/preconditions never drift.
    _since_applied = None
    if since is not None and str(since).strip():
        _sorted_nodes, _since_applied, _since_err = _apply_since_to_forest(
            _sorted_nodes,
            since_token=since,
            sort_by=_sort_by,
            direction=_sort_dir,
            cache_by_id=cache_by_id,
            curated_pivot_ts=None,
        )
        if _since_err:
            return {"success": False, "error": _since_err}
        if _sorted_nodes is None:
            _sorted_nodes = []
        node_count = sum(_node_count(n) for n in _sorted_nodes) if _sorted_nodes else 0
        depth = max((_depth(n) for n in _sorted_nodes), default=0)

    # ---- FOCUS: EXACT-OR-ERROR (mod #6). Unlike the lenient cache tail (an
    # unresolvable focus degrades to the whole document), a render_spec="modal"
    # DOM read of a FOCUSED row that cannot be resolved is a WRONG answer
    # wearing the 'exact modal read' label -- so we FAIL LOUD. Only a null
    # focus renders the whole captured tree.
    # PHASE 1 MULTI-SELECT (ap:MULTISEL) over a FROZEN DOM view: a mode='rows'
    # focus is handed VERBATIM to the materializer (which owns the minimal-
    # covering projection); we exact-or-error pre-validate every row against
    # the SAME sorted captured forest below, ALL-OR-NOTHING (a stale row fails
    # LOUD, mirroring the single-row mod #6 contract).
    _mat_focus_multi_dc: dict | None = (
        focus if (isinstance(focus, dict) and str(focus.get("mode") or "") == "rows")
        else None
    )
    _focus_leaf: str | None = None
    _focus_path: list[str] | None = None
    _focus_index_path: list[int] | None = None
    if _mat_focus_multi_dc is not None:
        _top_ids = {
            str(n.get("id") or n.get("uuid") or "")
            for n in _sorted_nodes if isinstance(n, dict)
        }
        for _mrow in (_mat_focus_multi_dc.get("rows") or []):
            _mu = str(_mrow.get("uuid") or "")
            _manc = [str(p) for p in (_mrow.get("ancestor_path") or []) if p]
            try:
                _mocc = int(_mrow.get("occurrence") or 0)
            except (TypeError, ValueError):
                _mocc = 0
            if _mu and _mu in _top_ids and not _manc:
                continue  # root-click element: whole top subtree
            _rip = None
            if _mu:
                _rip = client._resolve_focus_index_path(
                    _sorted_nodes, uuid=_mu, ancestor_path=_manc, occurrence=_mocc
                )
            if not _mu or _rip is None or client._node_uuid_at_index_path(
                _sorted_nodes, _rip
            ) != _mu:
                return {
                    "success": False,
                    "error": (
                        "A selected modal row could not be resolved in the "
                        "frozen captured tree (it may be stale after an edit, "
                        "or the sort/since changed the layout). Re-freeze the "
                        'dock and retry render_spec="modal".'
                    ),
                }
    if isinstance(focus, dict) and str(focus.get("mode") or "") == "row":
        _f_uuid = str(focus.get("uuid") or "")
        _f_anc = [str(p) for p in (focus.get("ancestor_path") or []) if p]
        try:
            _f_occ = int(focus.get("occurrence") or 0)
        except (TypeError, ValueError):
            _f_occ = 0
        if _f_uuid:
            _top_ids = {
                str(n.get("id") or n.get("uuid") or "")
                for n in _sorted_nodes if isinstance(n, dict)
            }
            _is_root_click = _f_uuid in _top_ids and not _f_anc
            if not _is_root_click:
                _resolved_ip = client._resolve_focus_index_path(
                    _sorted_nodes,
                    uuid=_f_uuid,
                    ancestor_path=_f_anc,
                    occurrence=_f_occ,
                )
                if _resolved_ip is None or client._node_uuid_at_index_path(
                    _sorted_nodes, _resolved_ip
                ) != _f_uuid:
                    return {
                        "success": False,
                        "error": (
                            "The selected modal row could not be resolved in the "
                            "frozen captured tree (it may be stale after an edit, "
                            "or the sort/since changed the layout). Re-freeze the "
                            'dock and retry render_spec="modal".'
                        ),
                    }
                _focus_leaf = _f_uuid
                _focus_path = list(_f_anc) + [_f_uuid]
                _focus_index_path = _resolved_ip

    # CANONICAL FOCUS (Phase 0.5 Step 8) -- minted ONCE here, above the
    # as_markdown split, and consumed by BOTH render branches via the SHARED
    # materializer core (materialize_from_document_forest). This mirrors the
    # cache tail's _render_cache_subtree_glimpse exactly: the two producers
    # (cache-tail and this DOM-capture sibling) differ ONLY in how they obtain
    # the document forest (the cache projection vs the normalize+sort+since of
    # this captured tree); from the document forest onward they are IDENTICAL,
    # so both converge on the ONE occurrence-exact focus + note-preserving
    # option-Y + render-forest-keyed policy authority (§5-Correction#2). We
    # build it ONLY when the EXACT-OR-ERROR resolution above produced a
    # resolved, round-trip-checked _focus_index_path (a real, occurrence-exact,
    # non-root focus); a None / root-click focus leaves it None so the
    # materializer renders the whole captured tree.
    _mat_focus_dc: dict | None = None
    if _focus_index_path is not None and _focus_leaf:
        _mat_focus_dc = {
            "mode": "row",
            "uuid": _focus_leaf,
            "ancestor_path": (_focus_path or [])[:-1] if _focus_path else [],
            "occurrence": 0,
        }
        try:
            _mat_focus_dc["occurrence"] = int(_f_occ)
        except (TypeError, ValueError, NameError):
            _mat_focus_dc["occurrence"] = 0

    # FOCUSED stats + focused forest come from the SAME materializer both
    # render branches use, so the top-half rows, the focused node_count/depth,
    # and the bottom render can never disagree on the option-Y shape. When
    # there is no resolved focus, _mat_focus_dc is None -> the materializer's
    # render_forest IS the whole (sorted + since-pruned) forest, and the
    # whole-scope node_count/depth computed above stand unchanged (the
    # materializer produces the identical whole document by construction).
    _mrd_dc = client.materialize_from_document_forest(
        _sorted_nodes,
        # PHASE 1 MULTI-SELECT: rows-focus (pre-validated) wins, else the
        # single-row _mat_focus_dc, else None (whole captured tree).
        focus=(_mat_focus_multi_dc if _mat_focus_multi_dc is not None else _mat_focus_dc),
        deprecated_ids=None,  # DEPBOD stays Markdown-only (v3.1 ②)
    )
    _focused_forest: list[dict] | None = None
    if _mat_focus_dc is not None or _mat_focus_multi_dc is not None:
        _focused_forest = _mrd_dc.render_forest
        node_count = _mrd_dc.node_count
        depth = _mrd_dc.depth

    # ---- HONEST render_scope echo (mod #7). NEVER masquerade as raw_root/
    # slice; a DOM capture is not a durable, re-projectable scope.
    render_scope = {
        "kind": "dom_capture",
        "durable_scope": False,
        "content_reproducible_if_saved": True,
        "live_gui_sync_supported": False,
        "live_gui_sync_skipped_reason": "dom_capture",
        "root_uuid": root_uuid_hint or (str(root.get("id") or root.get("uuid") or "")),
        "sort_by": (_sort_by or "none"),
        "sort_direction": _sort_dir,
        "since": (since or ""),
        "headings_only": bool(headings_only),
        "content_format": "markdown" if as_markdown else "preview_tree",
        "focus": (focus if isinstance(focus, dict) else None),
    }
    # SCOPED LIGHTNING ROD (ap:LRSCOPE): fold the opaque lightning selection
    # into the honest dom_capture echo so the client can repaint the ribbon and
    # (crucially) still treat the artifact as EPHEMERAL. content_format tracks
    # the selection: a gather is raw_text/root_only (the tag outline), every
    # other lightning mode is markdown/render_tree. The kind stays
    # 'dom_capture' -- NOT 'lightning_rod' -- because the SOURCE AXIS is what
    # matters for provenance (this is a non-durable captured-DOM artifact); the
    # `selection` field carries the WHAT-matched for display only.
    if isinstance(lightning_selection_echo, dict):
        render_scope["selection"] = lightning_selection_echo
        _lr_mode = str(lightning_selection_echo.get("mode") or "")
        if _lr_mode == "gather":
            render_scope["content_format"] = "raw_text"
            render_scope["tree_mode"] = "root_only"
    source_meta: dict = {"_source": "dom_capture", "render_scope": render_scope}

    # ---- Empty-window short-circuit (a valid `since` result) ---------------
    if _since_applied is not None and not _sorted_nodes:
        empty_payload: dict = {
            "success": True,
            "node_count": 0,
            "depth": 0,
            "since_applied": _since_applied,
            "empty_window": True,
        }
        empty_payload.update(source_meta)
        if as_markdown:
            empty_payload["preview_markdown"] = ""
        else:
            empty_payload["preview_tree"] = []
        return empty_payload

    # ---- Render through the SAME composer / serializer ---------------------
    # BOTH branches consume the ONE materialized document (_mrd_dc) built above
    # the split, so this DOM-capture producer is IDENTICAL-AFTER-document-forest
    # to the cache tail (§5-Correction#2): notes are never blanked (the
    # materializer's option-Y render_forest preserves them -- v3.1 hazard-a),
    # breadcrumb body suppression + rebase are render-forest-keyed POLICY, and
    # the focus is the single occurrence-exact authority.
    preview_tree = None
    preview_markdown = None
    if as_markdown:
        # Phase 0.5 Step 8 (ap:EXECLDG) -- the MARKDOWN DOM-capture branch now
        # routes through the shared materializer core, mirroring the cache
        # tail's Step-6 switchover. It consumes _mrd_dc.render_forest (the
        # note-preserving option-Y tree, or the whole captured tree when there
        # is no focus) + render_policy=_mrd_dc.policy_by_occurrence, with NO
        # focus_* params -- breadcrumb body suppression is now the policy's
        # occurrence/index-path-keyed set (B-full: a clean switchover on this
        # path; the legacy composer focus machinery stays intact for the
        # not-yet-migrated resolvers). deprecated_ids was None at materialize
        # time (DEPBOD is Markdown-only but a DOM capture has no Phase-2 plan,
        # so there is nothing to suppress -- byte-for-byte unchanged).
        _root_seed = False
        try:
            _seed_uuid = root_uuid_hint or str(root.get("id") or root.get("uuid") or "")
            if _seed_uuid:
                _root_seed = client._root_in_non_md_file_from_cache(_seed_uuid, cache_by_id)
        except Exception:
            _root_seed = False
        preview_markdown = client._build_markdown_preview_from_tree(
            _mrd_dc.render_forest,
            suppress_metadata=True,  # markdown mode always strips metadata
            root_in_non_md_file=_root_seed,
            headings_only=headings_only,
            # B-full: NO focus_* params -- suppression + rebase are policy-driven.
            render_policy=_mrd_dc.policy_by_occurrence,
        )
    else:
        # FULL/UUID mode -- headings_only guaranteed True by the guard above.
        # Phase 0.5 Step 7 (v3.1 ① hazard-a, cache-path TWIN): route through
        # the SAME materializer core so the abs-path map is built over the
        # NOTE-PRESERVING render_forest -- the breadcrumb FILE node's `→abs:`
        # leader survives instead of being lost to the old note-blanking prune.
        # (Because headings_only is guaranteed True here, the breadcrumb [note]
        # is already dropped by the headings_only flag, so the policy's
        # breadcrumb-body suppression is moot for THIS branch; the material
        # change is purely note-preservation for the abs map. We still pass
        # render_policy for uniformity + future full-body support.) The
        # materialized document (_mrd_dc) + focused stats were computed ONCE
        # above the split (Step 8), so this branch just consumes them.
        _full_nodes = _mrd_dc.render_forest
        abs_path_by_uuid = client._build_abs_path_map_for_preview(_full_nodes)
        preview_tree = client._annotate_preview_ids_and_build_tree(
            _full_nodes, "WG", abs_path_by_uuid=abs_path_by_uuid, headings_only=headings_only,
            render_policy=_mrd_dc.policy_by_occurrence,
        )

    # ---- Optional single compact .md disk write (markdown mode only) -------
    if output_file is not None and as_markdown and isinstance(preview_markdown, str):
        try:
            with open(output_file, "w", encoding="utf-8") as f:
                f.write(preview_markdown)
                if preview_markdown and not preview_markdown.endswith("\n"):
                    f.write("\n")
        except Exception as e:  # noqa: BLE001
            return {"success": False, "error": f"Failed to write output_file: {e}"}
        written: dict = {
            "success": True,
            "node_count": node_count,
            "depth": depth,
            "output_file": output_file,
            "bytes_written": len(preview_markdown.encode("utf-8")),
        }
        written.update(source_meta)
        if _since_applied is not None:
            written["since_applied"] = _since_applied
        return written

    payload: dict = {"success": True, "node_count": node_count, "depth": depth}
    payload.update(source_meta)
    if _since_applied is not None:
        payload["since_applied"] = _since_applied
    if preview_markdown is not None:
        payload["preview_markdown"] = preview_markdown
    else:
        payload["preview_tree"] = preview_tree
    # ---- NAVIGABLE TREE-VIEW ROWS (the top-half list). Built from the SAME
    # final forest the composer rendered -- the focus-pruned forest when a row
    # focus resolved, else the sorted+since-pruned forest -- via the ONE
    # row-identity authority (_build_modal_rows -> _iter_markdown_focus_rows),
    # so the top-half list and the bottom render agree on order/occurrence by
    # construction. WITHOUT this, a dom_capture render (the Scoped Lightning Rod
    # path) returns no rows and the client paints a BLANK top-half list even
    # though the bottom renders correctly -- the exact symptom this closes.
    # (The cache path's _render_cache_subtree_glimpse builds rows the same way;
    # this is the dom_capture sibling of that block, not a new mechanism.)
    try:
        _rows_forest = _focused_forest if _focused_forest is not None else _sorted_nodes
        _out_rows: list[dict] = []
        for _fr in (_rows_forest or []):
            if isinstance(_fr, dict):
                _out_rows.extend(client._build_modal_rows(_fr) or [])
        payload["rows"] = _out_rows
    except Exception:
        payload["rows"] = []
    return payload


# @beacon[
#   id=slice-groups@_glimpse_read_modal,
#   slice_labels=f8-expand,nexus--glimpse-extension,nexus--md-preview,ra-websocket,core-v1-keep,
#   kind=ast,
#   comment=THE render_spec="modal" path -- the primary 'GLIMPSE what I'm looking at in the docked modal' capability. Issues ONE Direction-A get_current_modal_render_spec WS query to the target tab via the generic _ws_request_response rail (request_id correlation; the tab answers from its OWN dockedSliceContext.render_spec + selected-row triple -- a LEAF query, NO nested back-to-tab round trip, so NO deadlock-note applies). Deserializes the reply's render_spec blob into a RenderProjectionSpec via from_render_spec_blob (the SAME normalizer every entry point uses), applies UUID prefix-grace to every UUID in the spec (root + focus triple) via _grace_resolve_spec_uuids against the /nodes-export cache, then dispatches by kind through _glimpse_dispatch_spec -> the existing focused-projection helpers. DETERMINISTIC end-to-end: the agent types ZERO UUIDs (the blob comes from the tab's own server-adopted scope), and SERVER code (not the agent) deserializes + re-projects, so this is the (b)-variant architecture Dan chose -- the Python composer stays the sole renderer, no client-string round-trips through the server. Fails loudly if the tab has no cache-sourced render to report (success:false + a clear message telling the human to Apply a slice / push a scope first).
# ]
async def _glimpse_read_modal(
    *,
    output_file: str | None,
    target_tab: str | None,
    ov_as_markdown: bool | None = None,
    ov_headings_only: bool | None = None,
    ov_sort_by: str | None = None,
    ov_sort_direction: str | None = None,
    ov_since: str | None = None,
) -> dict:
    """GLIMPSE exactly what the docked Markdown modal is currently showing.

    The ``render_spec="modal"`` path. Queries the target tab for its current
    dock scope + selected-row focus (a single Direction-A round trip), then
    re-projects that scope server-side through the SAME focused-projection
    helpers the explicit-arg GLIMPSE uses -- so the agent never types a UUID
    and the server (not the agent) owns deserialization + re-render.

    AGENT VIEW OVERRIDES (``ov_*``, TRI-STATE, all default ``None`` = inherit
    what the modal is showing): the agent MAY override the view knobs of the
    tab-sourced spec -- ``ov_as_markdown`` (e.g. ``False`` to harvest the exact
    UUIDs of the focused rows), ``ov_headings_only`` (the natural companion for
    a compact {UUID <-> title} table), ``ov_sort_by`` / ``ov_sort_direction`` /
    ``ov_since``. They are applied via the ONE shared override+guard seam
    :func:`_apply_modal_view_overrides_and_guard` (normalized merge through
    ``with_view_overrides`` + the LOUD focus/since guards) BEFORE dispatch, so
    the merged spec is re-normalized and guarded exactly once. ``None`` for a
    knob means 'show the agent whatever the human is looking at' (the default
    modal-read behavior).
    """
    import os as _os

    client = get_client()
    _grace_s = float(_os.getenv("WORKFLOWY_GLIMPSE_WS_GRACE_S", "6.0"))
    ws_conn, ws_queue = await get_ws_connection_with_grace_wait(max_wait_seconds=_grace_s)
    if not (ws_conn and ws_queue):
        return {
            "success": False,
            "error": (
                "No live Workflowy tab is connected to the GLIMPSE broker, so the "
                "docked modal's current view cannot be read. Open Workflowy (with "
                "the GLIMPSE extension connected) and retry."
            ),
        }

    # ONE Direction-A leaf query: ask the tab for its current dock render_spec
    # (+ selected-row focus merged in). Rides the generic request_id rail; the
    # broker routes the reply back to ONLY this MCP server. NOT tab_optional --
    # the modal's view is inherently tab-SPECIFIC (like GLIMPSE/extract_dom).
    try:
        reply = await client._ws_request_response(
            "get_current_modal_render_spec",
            ws_connection=ws_conn,
            ws_queue=ws_queue,
            target_tab=target_tab,
            timeout_s=15.0,
        )
    except Exception as e:  # noqa: BLE001
        return {"success": False, "error": f"Could not read the docked modal's view: {e}"}

    if not isinstance(reply, dict) or reply.get("success") is False:
        # The tab reports WHY (no cache-sourced render currently shown, etc.).
        msg = (
            reply.get("error")
            or reply.get("message")
            if isinstance(reply, dict)
            else None
        ) or (
            "The docked Markdown modal is not currently showing a cache-sourced "
            "render (apply a slice, or push a scope, then retry)."
        )
        return {"success": False, "error": str(msg)}

    # EXPLICIT TAGGED PAYLOAD UNION (mod #1): the tab reports WHICH kind of
    # payload it produced -- NEVER infer 'DOM captured' from the ABSENCE of a
    # render_spec. Two kinds:
    #   * 'cache_render_spec' (existing): a durable RenderProjectionSpec scope
    #     (slice / raw dump) -> _glimpse_dispatch_spec.
    #   * 'dom_captured_tree' (new): an EPHEMERAL frozen-DOM captured tree ->
    #     the sibling _glimpse_dispatch_dom_capture (a DIFFERENT source axis).
    # Anything else is a loud error (never silently guess).
    _payload_kind = str(reply.get("modal_payload_kind") or "")
    # Back-compat: an older client that emits a render_spec with no explicit
    # kind is treated as 'cache_render_spec'.
    if not _payload_kind and isinstance(reply.get("render_spec"), dict):
        _payload_kind = "cache_render_spec"

    if _payload_kind == "dom_captured_tree":
        # ---- DOM-FROZEN capture branch (mod #1). The tab pinned an ephemeral
        # captured tree at freeze; compose EXACTLY that tree. View knobs come
        # from the reply (what the human is looking at); agent ov_* overrides
        # are TRI-STATE (None = inherit). The focus/since guards mirror
        # _apply_modal_view_overrides_and_guard, adapted for the raw knobs.
        captured_tree = reply.get("captured_tree")
        if not isinstance(captured_tree, dict):
            return {
                "success": False,
                "error": (
                    "The docked modal reported a frozen DOM view but sent no "
                    'captured_tree. Re-freeze the dock and retry render_spec="modal".'
                ),
            }
        _focus = reply.get("focus") if isinstance(reply.get("focus"), dict) else None
        _root_hint = str(reply.get("root_uuid") or "")

        # Inherit-or-override each view knob (None override => inherit reply).
        _eff_as_markdown = (
            bool(ov_as_markdown) if ov_as_markdown is not None
            else bool(reply.get("as_markdown", True))
            if reply.get("as_markdown") is not None else True
        )
        _eff_headings_only = (
            bool(ov_headings_only) if ov_headings_only is not None
            else bool(reply.get("headings_only") or False)
        )
        _reply_sort_by = reply.get("sort_by")
        _eff_sort_by = (
            ov_sort_by if ov_sort_by is not None
            else (_reply_sort_by if _reply_sort_by in ("created", "modified") else None)
        )
        if _eff_sort_by not in ("created", "modified"):
            _eff_sort_by = None
        _eff_sort_dir = (
            ov_sort_direction if ov_sort_direction is not None
            else str(reply.get("sort_direction") or "asc")
        )
        if _eff_sort_dir not in ("asc", "desc"):
            _eff_sort_dir = "asc"
        _eff_since = (
            ov_since if ov_since is not None
            else (str(reply.get("since") or "") or None)
        )

        # LOUD focus guards (mods #6-adjacent, mirroring the spec seam): a
        # FOCUSED row cannot take a sort or since OVERRIDE (only an inherited
        # one -- which is literally what the modal shows -- is fine).
        _has_focus = isinstance(_focus, dict) and bool(_focus.get("uuid"))
        if _has_focus and (ov_sort_by is not None or ov_sort_direction is not None):
            return {
                "success": False,
                "error": (
                    "A sort override cannot be applied to a FOCUSED modal view "
                    "(you have a row selected). Re-root the modal at that subtree "
                    "first, then sort."
                ),
            }
        if _has_focus and ov_since is not None:
            return {
                "success": False,
                "error": (
                    "A `since` override cannot be applied to a FOCUSED modal view "
                    "(you have a row selected). Re-root the modal at that subtree "
                    "first, then apply `since`."
                ),
            }

        # Standard `since` preconditions on the FINAL effective knobs (via the
        # ONE shared classifier). A DOM capture has NO slice tag set, so
        # 'curated' is always rejected here (requires_slice_group).
        if _eff_since is not None and str(_eff_since).strip():
            _cls = _classify_since_token(_eff_since)
            if _cls["error"]:
                return {"success": False, "error": _cls["error"]}
            if _cls["requires_sort"] and _eff_sort_by not in ("created", "modified"):
                return {
                    "success": False,
                    "error": (
                        "This `since` form needs an active created/modified sort. "
                        "Pass sort_by='created' (or 'modified'), or sort the modal "
                        "view first."
                    ),
                }
            if _cls["requires_slice_group"]:
                return {
                    "success": False,
                    "error": (
                        "since='curated' requires a slice-group scope; the docked "
                        "modal is showing a DOM-captured (non-slice) view, which "
                        "has no curation cursor."
                    ),
                }

        return await _glimpse_dispatch_dom_capture(
            captured_tree=captured_tree,
            root_uuid_hint=_root_hint,
            focus=_focus,
            as_markdown=_eff_as_markdown,
            headings_only=_eff_headings_only,
            sort_by=_eff_sort_by,
            sort_direction=_eff_sort_dir,
            since=_eff_since,
            output_file=output_file,
        )

    if _payload_kind and _payload_kind != "cache_render_spec":
        return {
            "success": False,
            "error": (
                f"The docked modal returned an unrecognized payload kind "
                f"{_payload_kind!r}; cannot re-project it."
            ),
        }

    blob = reply.get("render_spec")
    if not isinstance(blob, dict):
        return {
            "success": False,
            "error": (
                "The docked modal returned no render_spec (it is not showing a "
                "cache-sourced slice/raw-dump render right now)."
            ),
        }

    spec = RenderProjectionSpec.from_render_spec_blob(blob)

    # UUID prefix-grace over the spec's UUIDs (belt-and-suspenders here -- these
    # came from the tab's own server-adopted scope -- but the SAME hardening the
    # pasted-blob path relies on, applied through one code path).
    try:
        all_nodes = client._get_nodes_export_cache_nodes() or []
        cache_by_id = {
            str(n["id"]): n for n in all_nodes if isinstance(n, dict) and n.get("id")
        }
        spec = _grace_resolve_spec_uuids(spec, cache_by_id)
    except Exception:
        # Cache unavailable -> skip grace (the downstream helpers surface their
        # own cache-miss errors); never fail the whole read on a grace hiccup.
        pass

    # ⛔ LOUD-FAIL ON FOCUS INTENT-LOSS (ap:MULTISEL / Dan's hard requirement).
    # A focus that was INTENDED in the tab's reply blob but has COLLAPSED to
    # None (or to an empty rows list) during deserialize/canonicalize/grace must
    # NEVER silently fall through to the whole-document render. That fallback
    # would dump the ENTIRE modal root -- potentially MEGABYTES -- into the
    # agent conversation on what is really a failure, which is both wrong and a
    # conversation-crasher. Distinguish INTENT from ABSENCE using the RAW reply
    # blob (still visible here): only a genuinely absent/empty incoming focus
    # legitimately means 'whole document'. A non-empty incoming focus that did
    # not survive is a hard error.
    _blob_focus = blob.get("focus") if isinstance(blob, dict) else None
    _focus_intended = False
    if isinstance(_blob_focus, dict):
        _bf_mode = str(_blob_focus.get("mode") or "row").strip().lower()
        if _bf_mode == "rows":
            _focus_intended = bool(
                [r for r in (_blob_focus.get("rows") or []) if isinstance(r, dict) and (r or {}).get("uuid")]
            )
        else:
            _focus_intended = bool(str(_blob_focus.get("uuid") or "").strip())
    _focus_survived = isinstance(spec.focus, dict) and (
        bool(str(spec.focus.get("uuid") or "").strip())
        or bool([r for r in (spec.focus.get("rows") or []) if isinstance(r, dict) and (r or {}).get("uuid")])
    )
    if _focus_intended and not _focus_survived:
        return {
            "success": False,
            "error": (
                "The docked modal reported a selection (a focus), but it could "
                "not be resolved server-side, so this render was ABORTED rather "
                "than silently falling back to rendering the entire modal root "
                "(which could be very large). Re-select the node(s) in the "
                "modal and retry render_spec=\"modal\", or refresh the nodes "
                "cache if Workflowy was edited since the last refresh."
            ),
            "focus_intent_lost": True,
        }

    # AGENT VIEW OVERRIDES + LOUD GUARDS -- applied ONCE on the final resolved
    # spec via the ONE shared seam (both render_spec sub-paths use it). None
    # overrides inherit the modal's own view; a rejected combination (sort/
    # since with a focused row, a bad since precondition) returns loudly here.
    spec, _ov_err = _apply_modal_view_overrides_and_guard(
        spec,
        as_markdown=ov_as_markdown,
        headings_only=ov_headings_only,
        sort_by=ov_sort_by,
        sort_direction=ov_sort_direction,
        since=ov_since,
    )
    if _ov_err is not None:
        return _ov_err

    return await _glimpse_dispatch_spec(spec, output_file=output_file, target_tab=target_tab)


# @beacon[
#   id=slice-groups@_shape_glimpse_family_return,
#   slice_labels=nexus--glimpse-extension,nexus--md-preview,core-v1-keep,
#   kind=ast,
#   comment=THE ONE agent-facing output-contract finalizer for the GLIMPSE FAMILY of MCP tools (workflowy_glimpse + lightning_rod). Given the rich internal result dict every render helper builds, it delivers to the AGENT exactly what the human wants to see -- and nothing redundant. Rule: (1) output_file set -> pass the file-write summary through unchanged (the disk write is the deliverable, not the string). (2) result is not a dict -> already a bare value, pass through. (3) MARKDOWN / RAW-TEXT mode -- a RENDERED TEXT STRING is present -> return it RAW (real newlines, like read_text_file), NOTHING ELSE: preview_markdown (every Markdown-mode render across GLIMPSE live-DOM / slice_group / raw root_uuid / render_spec modal+blob / dom_capture, AND Lightning Rod render_tags/render_search/render_symbols) OR preview_text (the Lightning Rod gather raw-text tag outline, byte-identical to the modal's Gather). The rendered string IS the whole semantic payload in this mode, so no envelope is wanted. This is the single future-proof seam: ANY future raw-text mode just fills preview_text (or preview_markdown) and is delivered raw with ZERO further change here. (4) FULL / UUID mode -- a preview_tree is present -> return the STRUCTURED DICT, preserving preview_tree AND all the genuinely-useful metadata (node_count, depth, _source, render_scope, since_applied, ...), but STRIPPING ONLY the redundant CONTENT twins: `rows` (modal tree-view metadata that duplicates preview_tree) and any stray preview_markdown/preview_text; additionally, when headings_only=True (the compact UUID-harvest pass), strip bulky live-DOM raw `root`/`children` to keep the payload small. Full mode is for structural / UUID work, so the stats ARE wanted here -- only the duplicative rows/markdown clutter is dropped. (5) everything else (errors success:false, push_to_modal acks, gather's structured tag list when preview_text is somehow absent, empty payloads with neither field) -> pass the structured dict through unchanged so failures/acks still signal correctly. The rich internal payloads (rows, render_scope, since_applied, node_count) are LEFT INTACT on the helper returns -- they still flow to the browser/modal WS reply handlers that need them; this finalizer only shapes the AGENT-facing tool return. preview_markdown is checked before preview_text before preview_tree: at most one is ever populated on a given result, so order is belt-and-suspenders.
# ]
def _shape_glimpse_family_return(result, *, output_file, headings_only: bool = False):
    """Shape a GLIMPSE-family internal result into the agent-facing return.

    MARKDOWN / raw-text modes -> the raw rendered STRING (nothing else).
    FULL / UUID mode -> the structured dict WITH ``preview_tree`` and all the
    useful metadata (node_count, depth, _source, render_scope, since_applied,
    ...) but WITHOUT the redundant semantic-content twins (``rows`` and any
    stray ``preview_markdown``/``preview_text``). In the special full-mode
    ``headings_only`` UUID-harvest pass, also drop the bulky live-DOM raw
    ``root``/``children`` tree so the result stays a compact UUID↔heading map.
    Everything else (errors, push acks, file summaries, discovery dicts) ->
    unchanged. See the beacon above for the full contract.
    """
    # output_file: the deliverable is the written file + its summary, not the
    # in-memory string. Pass through untouched (byte-for-byte prior behavior).
    if output_file is not None:
        return result
    if not isinstance(result, dict):
        return result
    # MARKDOWN / raw-text mode: a rendered text string is the ENTIRE semantic
    # payload -> return it raw (real newlines, like read_text_file), nothing
    # else. (preview_markdown is the Markdown render; preview_text is the
    # Lightning Rod gather tag outline.)
    _md = result.get("preview_markdown")
    if isinstance(_md, str):
        return _md
    _txt = result.get("preview_text")
    if isinstance(_txt, str):
        return _txt
    # FULL / UUID mode: keep the structured dict (node_count, depth, _source,
    # render_scope, since_applied, ... are all genuinely useful for structural
    # / UUID work) but STRIP the redundant CONTENT twins: `rows` (the modal
    # tree-view metadata that duplicates preview_tree) and any stray
    # preview_markdown/preview_text (mutually exclusive with preview_tree in
    # practice, dropped defensively). In headings_only full/UUID mode -- the
    # common compact UUID-harvest pass -- also strip the bulky live-DOM raw
    # `root` / `children` tree; when headings_only is False, keep it because
    # that fuller mode is explicitly asking for more payload/metadata.
    if result.get("preview_tree") is not None:
        _drop = {"rows", "preview_markdown", "preview_text"}
        if headings_only:
            _drop.update({"root", "children"})
        return {k: v for k, v in result.items() if k not in _drop}
    # Errors / push acks / discovery lists / empty payloads -> unchanged.
    return result


# Tool: GLIMPSE (Read Node Trees)
@mcp.tool(
    name="workflowy_glimpse",
    description="Load the currently-visible Workflowy subtree into context (no file intermediary). GLIMPSE command for direct context loading. Auto-resolves to whatever bullet the user is currently zoomed into in Workflowy — no UUID needed. Defaults to compact Markdown mode (as_markdown=True): a clean pseudo-document with Cartographer metadata stripped and no UUIDs shown. This Markdown rendering works excellently even for SOURCE-CODE Cartographer beacon slices (not just Markdown files): it roughly halves the token cost of the response versus the bracketed JSON form, and the prettified Markdown (file-break headers, one heading per function/class/constant with its full signature, slurped docstrings and comments as flowing prose, slice-label tags inline) materially improves the readability of source-code beacon slices. The only thing dropped is inline UUIDs — use read_text_snippet_by_symbol to read mapped source by function/class/beacon name when needed. Pass as_markdown=False for the bracketed preview_tree form with UUIDs inline (use only when you specifically need UUIDs for a structural op). Optional output_file writes the result to disk: single Markdown file when as_markdown=True (the default), JSON (structured node tree with UUIDs + companion Markdown view) when as_markdown=False. Optional target_tab selects WHICH Workflowy tab to GLIMPSE when several are open: pass a tab alias or an endpoint_id; resolved alias-first by exact whole-string match. The alias MAY contain spaces (a multi-word phrase such as 'my big project' is fine) — pass it verbatim, exactly as the user named the tab; it is never split into tokens. Omit it for the common single-tab case (auto-selected); with multiple tabs and no target_tab you get an actionable error listing the available tab aliases. For UUID-targeted reads of arbitrary subtrees, use workflowy_scry. Optional slice_group makes GLIMPSE UNIVERSAL: instead of reading the live Workflowy expansion state over the DOM, it projects a named F8 SLICE GROUP straight from the /nodes-export cache (NO human at the GUI, NO live expansion needed) and renders it through the exact same composer, so the output is structurally identical to a live-DOM GLIMPSE of that same expanded slice. Pass the slice group's id (prefix-tolerant, like other UUID args) OR its name; the group's stored Root UUID scopes the projection and its tag prefixes select membership. The only WebSocket touch in this mode is the tab-agnostic slice-group CONFIG read (not a DOM extraction). Use list_slice_groups to see available groups. Optional root_uuid takes an even simpler cache-only RAW-DUMP path: pass any bare Workflowy UUID (prefix-tolerant) and GLIMPSE projects the COMPLETE subtree beneath it from the /nodes-export cache — EVERY descendant, no slice/tag filtering, no expand/suppress/deprecated policy — rendered through the same composer, with NO live expansion state and NO WebSocket touch at all. This is 'SCRY-as-Markdown': read everything under any UUID server-side. You MAY pass slice_group AND root_uuid TOGETHER: the group supplies its tags/policy but the projection is SCOPED TO your root_uuid (an OVERRIDE root replacing the group's stored default root) -- 'run my <group> lens, but rooted HERE' (e.g. point a lens at a descendant of a suppression node to spotlight what was suppressed; any existing node is a valid scope, no ancestor/containment relationship required). So the (slice_group, root_uuid) presence is the whole server-side truth table: root_uuid only = raw dump; slice_group only = slice at the group root; BOTH = slice at the override root. When both are omitted, GLIMPSE behaves exactly as before (live DOM). Optional headings_only=True emits ONLY heading/title text and drops every node's note body -- the token-slashing 'titles only' view (structure without content), honored in BOTH Markdown mode (drops note bodies) and full/UUID mode (drops the inline [note] suffix); it is orthogonal and applies to the live-DOM, slice_group, and root_uuid paths alike. Optional since shows only the RECENT TAIL. THREE forms: (A) a TIME WINDOW like since='1w' / '3d' / '12h' (units s|m|h|d|w; a bare number means days) keeps every branch whose date is within the window of the DATA'S LEADING EDGE (newest branch-date minus the window -- NOT wall-clock now, so 'last 1 week' on data whose newest item is 2 years old means the week ending at that 2-year-old edge); works on the live-DOM, slice_group, and root_uuid paths. (B) since='curated' is the SELF-MAINTAINING CURATION CURSOR and REQUIRES slice_group: the pivot is the most-recent node under the group's root that carries ANY of the group's tags (INCLUDING --deprecated/--suppress variants, since triaging a tag is itself curation), so the result is exactly the UNCURATED TAIL = everything added since the last curation pass; as you tag those nodes the high-water mark advances and the tail shrinks to empty. (C) an ITEM COUNT like since='last 10' (or 'last 10 items') keeps the LAST N LEAF nodes of the final render order -- the tail of whatever order is in effect (most-recent under an ascending chronological sort, earliest under descending, last-in-document-order when unsorted). Unlike (A) and (B), the item count is ORTHOGONAL to sort: it needs NO sort_by (it counts leaves in the current order) and works on every path (live-DOM, slice_group, root_uuid, modal). It counts LEAVES only; a subtree with K leaves consumes K of the count. `since` is applied LAST, after Phase 1/2/3 and the sort. Forms A and B REQUIRE an active sort_by (created|modified) because their pivot is a branch-date; since with no sort_by for those forms, or since='curated' without slice_group, is a loud error (item-count is exempt). ⚠️ SLICE↔WORKFLOWY-GUI DIVERGENCE (matters ONLY if you try to reproduce a slice_group GLIMPSE in the docked Markdown modal AND sync it back to the live Workflowy pane): the slice_group render intentionally diverges from what Workflowy's own search box can reproduce, in TWO ways. (1) To make the live search box surface the slice, the server auto-populates it with EVERY tag variant it finds in the full descendant tree under the group's Root UUID — including tags that are one of the group's prefixes PLUS an arbitrary extra middle segment (so a personal variant of a slice tag still matches), each with its own deprecated-negation. This can EXPLODE the search string; there is a hard cutoff, so for a complex slice with many tag variants the GUI search may be REFUSED and you simply cannot reproduce that slice in the Workflowy search box (the server render/GLIMPSE itself is unaffected — only the GUI-sync shortcut). (2) The slice_group GLIMPSE (and the Markdown modal) HIDE the childless “zombie” root-contraction nodes left behind by a collapsed suppressed/deprecated subtree; the live Workflowy GUI CANNOT hide those (collapse hides a node's descendants but keeps the node itself), so the reproduced GUI view will still show them as collapsed bullets. Both divergences are by design and are surfaced in the modal UI; they never affect the correctness of the GLIMPSE output itself. Optional push_to_modal=True (SLICE-GROUP ONLY) does NOT return the slice to you; it COMMANDS the target Workflowy tab to render that slice group into its docked Markdown modal — the server-push equivalent of the human clicking the green APPLY button — honoring your sort_by/sort_direction (and since) as an explicit override so you can push a scope pre-sorted (e.g. by creation date). It works for ANY server-side scope: slice_group (push the named slice), root_uuid (push a RAW DUMP of that subtree -- the zero-token 'show me this anchor, in full' command), or BOTH (the group's lens scoped to an override root). It errors ONLY on a bare live-DOM GLIMPSE (neither scope -- nothing to project); returns a small ack, not content. Optional render_spec is the 'GLIMPSE exactly what I'm looking at in the docked Markdown modal' surface -- ONE argument doing double duty that, when present, fully specifies the render and short-circuits every other scope arg. Pass render_spec='modal' (the primary, one-call path) to have the server ask the target tab what its docked modal is CURRENTLY showing (its current scope + selected-row focus) and re-project that exact view server-side -- the agent supplies NO UUIDs at all, which eliminates focus-UUID hallucination at the source (requires the dock to be showing a cache-sourced render; else an actionable error). OR pass render_spec=<a full render-spec object, or a JSON string of one> (the fallback paste path): the dock's per-row 'copy GLIMPSE focus' button copies exactly this blob -- the current scope with the selected row folded in as its focus field -- so a human can hand it to the agent verbatim to reproduce that focused view without a round trip; the server deserializes it and applies UUID prefix-grace to every UUID it carries before the exact occurrence-match. (render_spec REPLACED the older bare focus triple argument: a row triple is simply the focus FIELD of a spec blob, so the blob subsumes it and the 'modal' path removes the need to type it at all.)"
)
# @beacon[
#   id=auto-beacon@glimpse-rxug,
#   role=glimpse(output_file, as_markdown: bool, target_tab, sort_by, sort_direction, slice_group, root_uuid, headings_only, render_spec),
#   slice_labels=nexus--glimpse-extension,core-v1-keep,nexus--md-preview,f8-expand,
#   kind=ast,
# ]
async def glimpse(
    output_file: str | None = None,
    as_markdown: bool | None = None,
    target_tab: str | None = None,
    sort_by: str | None = None,
    sort_direction: str = "asc",
    slice_group: str | None = None,
    root_uuid: str | None = None,
    headings_only: bool | None = None,
    since: str | None = None,
    push_to_modal: bool = False,
    match_scope: str = "name_and_note",
    descend_policy: str = "all",
    render_spec: str | dict[str, Any] | None = None,
) -> Any:
    """Load the currently-visible Workflowy subtree into agent context.

    RETURN CONTRACT (the GLIMPSE-family agent-facing shape, via
    ``_shape_glimpse_family_return``): in Markdown mode this returns the RAW
    Markdown STRING (real newlines, exactly like ``read_text_file`` -- no JSON
    envelope, no ``rows``); in full/UUID mode it returns the structured dict
    with ``preview_tree`` PLUS the useful metadata (node_count, depth,
    _source, render_scope, ...), minus only the redundant ``rows`` content
    twin; ``output_file`` writes and error/ack payloads return the structured
    dict unchanged. Hence the ``Any`` annotation (str | list | dict).

    GLIMPSE command - efficient context loading for agent analysis.

    Auto-resolves to whatever bullet the user is currently zoomed into in
    Workflowy. The Chrome/Electron extension finds the DOM element carrying
    CSS class ``project root`` (Workflowy's own marker for the zoomed-in
    node) and walks its subtree. No UUID is needed or accepted; this is by
    design — the agent should follow the user's natural zoom-in/zoom-out
    workflow rather than navigate by hardcoded UUIDs. If you need a
    UUID-targeted read of an arbitrary subtree (independent of the user's
    current zoom), use ``workflowy_scry`` instead.

    Args:
        output_file: Optional absolute path; if provided, write the GLIMPSE
            result to disk. The disk-write format is selected by as_markdown:
            - as_markdown=False: structured JSON export (WebSocket+API merge
              with has_hidden_children / children_status annotations,
              original_ids_seen ledger, full node tree) + a companion
              Markdown view written alongside as <output_file>.md.
            - as_markdown=True: single compact Markdown file written directly
              to output_file.
        as_markdown: Defaults to True. When True (the default), both the
            in-memory preview and the on-disk output (when output_file is
            provided) use the compact Markdown heading + note text form
            instead of the bracketed preview_tree / structured JSON form.
            Markdown mode also strips generated Cartographer metadata
            blocks (MD_PATH, AST_QUALNAME, BEACON blocks) from notes so the
            output reads as a clean pseudo-document.

            This is the preferred default even for SOURCE-CODE Cartographer
            slices — not just for Markdown files. Despite the name, the
            flag describes the OUTPUT FORMAT (render the result *as*
            Markdown), not the kind of thing being rendered, so it applies
            equally well to a slice of Python/JS/TS/Vue/SQL/shell source.
            Two concrete wins for source code:
              * Token cost: the Markdown form is dramatically cheaper than
                the bracketed JSON preview_tree — roughly half the tokens
                on a typical multi-file beacon slice — because it drops
                UUIDs, positional indices, and JSON scaffolding.
              * Readability: the prettified Markdown reads like a code
                outline. File boundaries are unmistakable (the per-file
                header + Path: + LINE COUNT: triad), each function / class /
                constant is its own heading carrying its full signature,
                slurped docstrings and adjacent comments render as flowing
                prose, and slice-label tags appear inline on the heading.
                This makes source-code beacon slices materially easier to
                navigate than the JSON form.
            The only thing dropped is inline UUIDs, and those are rarely
            needed (use read_text_snippet_by_symbol to read mapped source
            by function/class/beacon name; it resolves symbols even if they
            were not visible in the GLIMPSE).

            Pass as_markdown=False to get the bracketed preview_tree form,
            which preserves the metadata blocks and shows UUIDs inline —
            use it only when you specifically need a UUID for a structural
            operation (e.g. targeting an ETCH parent or a move_node).
        target_tab: Optional string naming WHICH Workflowy tab to
            GLIMPSE when more than one is connected to the broker. Accepts a
            human-set tab ALIAS OR an opaque endpoint_id; the broker resolves
            it ALIAS-FIRST (by exact, whole-string match), then falls back to
            endpoint_id. The alias may be a multi-word PHRASE containing
            spaces (e.g. "spine" or "my big project") — pass it verbatim,
            exactly as the user named the tab, including internal spaces; it
            is matched as a whole string, never split into tokens. Leave None
            for the common single-tab case (the broker auto-selects the only
            connected tab). With multiple tabs and no target_tab, the broker
            returns an actionable error listing the available tabs.
        sort_by: Optional Markdown-mode reorder of the rendered pseudo-
            document by node timestamp. None (default) preserves natural
            document order (current behavior). "created" sorts by each LEAF's
            own creation time (an append-log view: the things you created, in
            creation order, each carried with its full ancestor path).
            "modified" sorts each root->leaf BRANCH by the most-recent edit
            time anywhere on that branch (a "what did I touch most recently"
            view). When a branch's ancestors are straddled in time by another
            branch, the shared ancestor (e.g. a file/heading) is re-emitted to
            preserve context — exactly like the natural file-leader repetition.
            Only affects as_markdown=True output; the bracketed UUID tree is
            never reordered. Identical sorting applies in the docked Markdown
            modal via its sort widget (shared server-side composer).
        sort_direction: "asc" (default; oldest/least-recent first) or "desc"
            (most-recent first). Ignored when sort_by is None.
        slice_group: Optional F8 slice-group id (prefix-tolerant) OR name.
            When provided, GLIMPSE takes its CACHE-ONLY path: it does NOT read
            the live Workflowy DOM/expansion state at all. Instead it reads the
            slice-group config (a tab-agnostic options read -- the only
            WebSocket touch), resolves the group's Root UUID + tag prefixes,
            projects the slice subtree directly from the /nodes-export cache,
            and renders it through the SAME composer the live-DOM path uses --
            so the output is structurally identical to a live-DOM GLIMPSE of
            that same expanded slice, with no human at the GUI. This makes
            session initialization replayable inside an automated agent loop.
            When None (the default), GLIMPSE behaves exactly as before (live
            DOM). target_tab/as_markdown/output_file/sort_by/sort_direction all
            still apply in slice_group mode.
        root_uuid: Optional Workflowy node handle -- a UUID (exact or a unique
            prefix) OR an [ap:CORE] anchor-point handle (NOT a source-code
            symbol; that is meaningless for a projection scope). When
            provided, GLIMPSE takes a pure CACHE-ONLY RAW-DUMP path: it projects
            the COMPLETE subtree beneath root_uuid straight from the
            /nodes-export cache -- EVERY descendant, with no slice membership
            filter and no expand/suppress/deprecated policy -- and renders it
            through the SAME composer the live-DOM path uses. This is
            "SCRY-as-Markdown": read everything under any UUID server-side, with
            NO live Workflowy expansion state AND NO WebSocket touch at all
            (unlike slice_group, which does one tab-agnostic config read). The
            handle is resolved against the cache (exact UUID -> unique UUID
            prefix -> [ap:CORE] anchor-point handle; an ambiguous prefix or
            duplicated AP-ID returns a 'did you mean?' disambiguation; no match
            is a cache-miss error). This SAME UUID-or-AP-ID resolution applies
            to the raw-dump root, the slice-override root, AND a push root, so
            you can pass an anchor's [ap:CORE] handle anywhere a root_uuid is
            accepted. (slice_group is a DIFFERENT namespace -- a group id / name
            -- and does NOT accept an AP-ID; if you want a slice's lens rooted
            at an anchor, pass slice_group=<the lens> with root_uuid=[ap:CORE].)
            as_markdown/output_file/sort_by/sort_direction all still
            apply. Passing BOTH slice_group AND root_uuid is the COMBINED mode:
            the group supplies its tags/policy but root_uuid OVERRIDES the
            group's stored default root as the projection scope ('run my
            <group> lens, but rooted HERE' -- e.g. spotlight a descendant of a
            suppression node). Any cache-present node is a valid override scope;
            there is DELIBERATELY no ancestor/containment requirement between
            the two roots. So the (slice_group, root_uuid) presence defines the
            whole server-side truth table: root_uuid only = raw dump;
            slice_group only = slice at the group root; BOTH = slice at the
            override root. When None (the default), GLIMPSE behaves as before
            (live DOM, unless slice_group is set).
        headings_only: Defaults to False. When True, emit ONLY heading/title
            text and DROP every node's note body -- the token-slashing
            "titles only" view (structure without content). Honored in BOTH
            output formats: in Markdown mode (as_markdown=True) it suppresses
            all note-body emission (and markdown-in-markdown embedding),
            leaving just the heading lines; in full/UUID mode
            (as_markdown=False) it drops the inline ``[note]`` suffix, leaving
            just the node name (+ UUID / preview_id / abs-path). Orthogonal to
            every other arg -- it applies to the live-DOM GLIMPSE, the
            slice_group cache path, and the root_uuid cache path alike.
        since: Optional RECENT-TAIL filter. Applied LAST -- after Phase 1/2/3
            membership+expansion AND after the timestamp sort -- so it filters
            exactly the final ordered branches. THREE forms; the FIRST TWO are
            branch-date pivots that REQUIRE an active ``sort_by`` (``created``
            or ``modified``) and pick a pivot then keep only branches beyond
            it; the THIRD is an item count that is ORTHOGONAL to sort:

            * Form A -- TIME WINDOW. A duration token: ``"1w"`` / ``"3d"`` /
              ``"12h"`` / ``"90m"`` / ``"45s"`` (units s|m|h|d|w); a BARE
              number means DAYS (``"7"`` == one week). The window is anchored
              to the DATA'S LEADING EDGE, not wall-clock now: ascending keeps
              branches with date > (newest branch-date - window). So "last 1
              week" on data whose newest item is 2 years old returns the week
              ENDING at that 2-year-old edge. Works on ALL three sources
              (live-DOM, slice_group, root_uuid). REQUIRES a sort.

            * Form B -- ``"curated"`` (the self-maintaining CURATION CURSOR).
              REQUIRES ``slice_group`` AND a sort. The pivot is the branch-date
              of the MOST RECENT node under the group's root that carries ANY
              tag matching the group's prefixes -- INCLUDING ``--deprecated`` /
              ``--suppress`` variants, because deprecating/suppressing a tag
              is itself a curation act you should not re-encounter. The
              result is therefore the UNCURATED TAIL: everything created since
              the last curation pass. As you tag those nodes, the high-water
              mark advances and the tail shrinks toward empty. If nothing
              under the root is curated yet, the whole subtree is returned
              (all of it is "new since last curated"). Invalid (loud error)
              on the live-DOM and bare-root_uuid paths, which have no slice
              membership to define "curated".

            * Form C -- ITEM COUNT. ``"last N"`` (or ``"last N items"``), e.g.
              ``"last 10"``. Keeps the LAST N LEAF nodes of the FINAL render
              order -- the tail of whatever order is in effect. It is
              ORTHOGONAL to sort: it needs NO ``sort_by`` (with a chronological
              sort the tail is the most-recent N under ascending / earliest N
              under descending; unsorted it is the last N in document order),
              and it works on EVERY path (live-DOM, slice_group, root_uuid,
              and the docked modal). It counts LEAVES only -- a node with no
              visible children in the final tree -- so a subtree with K leaves
              consumes K of the count (first pass: no nestedness weighting).
              N >= the leaf count returns everything unchanged. A bare
              ``"last"`` with no N is a malformed item-count (loud error), NOT
              a time window.

            ``sort_direction`` participates (Forms A/B/C): ascending (the
            intended mode) keeps the newest tail; descending keeps the oldest
            tail (a don't-care corner, handled for completeness). The response
            echoes a ``since_applied`` block -- ``{form:"window"|"curated",
            pivot_ts:N}`` for A/B or ``{form:"item_count", count:N}`` for C --
            and, when nothing survives, ``empty_window: true`` (a valid answer,
            e.g. once the curation cursor has caught up).
        push_to_modal: Defaults to False. When True, GLIMPSE does NOT return the
            rendered content to the agent; instead it COMMANDS the target
            Workflowy tab to render the requested server-side SCOPE straight
            into its docked Markdown modal -- the server-push equivalent of the
            human clicking the green APPLY button. The tab runs the exact same
            shared apply path (cache projection -> dock render -> live-GUI-sync
            watcher) a manual APPLY runs, so the result is identical. The
            AGENT-SUPPLIED sort_by/sort_direction (and since) are honored as an
            EXPLICIT override (the push never reads or mutates the tab's global
            dock sort), so you can push pre-sorted by creation date, etc.
            Works for ANY server-side scope, mirroring the truth table above:
            slice_group (push the named slice), root_uuid (push a RAW DUMP of
            that subtree -- the zero-token 'show me this anchor, in full'
            command that gives full human-readable visibility at NO agent-token
            cost, since the agent never ingests the content), or BOTH (the
            group's lens scoped to an override root). It is an error ONLY on a
            bare live-DOM GLIMPSE (neither scope -- nothing to project). For a
            raw-dump push there is no slice search / expand-collapse plan, so
            NO live-GUI-sync watcher is installed (the modal render is complete
            by construction regardless). Returns a small ack (success + the
            scope pushed + the sort), not content.
        match_scope: SELECTION-stage scope knob. Controls WHERE slice-group
            tag MEMBERSHIP looks for a matching tag:
              * "name_and_note" (default -- prior behavior): a tag matches
                whether it lives in the node's NAME (title) or its NOTE body,
                matching how a pasted Workflowy tag-search behaves.
              * "name": a node is admitted to the slice ONLY if the matching
                tag lives in its NAME (title); tags living only in the note
                body do NOT pull the node into the slice.
            APPLICABILITY: this is a PREDICATE (search) concern, so it applies
            ONLY to the slice_group path (whose membership is tag-defined) --
            including a slice_group+root_uuid override and a slice_group push.
            It is NOT meaningful for a live-DOM GLIMPSE (no server-side
            predicate; the human's expansion IS the selection) nor for a bare
            root_uuid RAW DUMP (every descendant is included unconditionally),
            so passing match_scope="name" on either of those paths is a LOUD
            error rather than a silent no-op. It is ORTHOGONAL to the
            --expand/--suppress/--deprecated postfix OPERATION policy (a
            separate, always-name-authored later stage), which is untouched.
            NOTE (documented divergence): with match_scope="name" the server
            render can differ slightly from what a pasted Workflowy search box
            would surface (Workflowy has no title-only tag mode); this is the
            accepted 'moored mode' light divergence -- press Refresh / re-sync
            when you want the live pane to match.
        render_spec: The 'GLIMPSE the docked Markdown modal' surface. ONE
            argument doing DOUBLE DUTY; when present it fully specifies the
            render and SHORT-CIRCUITS every other scope arg (slice_group /
            root_uuid / match_scope / descend_policy / sort / since /
            headings_only are all ignored -- the spec carries its own).
              * render_spec="modal" (the PRIMARY, one-call path): 'GLIMPSE
                exactly what I'm looking at in the docked modal, right now.'
                The server sends ONE WebSocket query to the target tab, which
                answers with the scope + selected-row focus it is CURRENTLY
                showing (from its own server-adopted render state); the server
                then re-projects that scope server-side. The agent supplies NO
                UUIDs at all -- this is the whole point, eliminating focus-UUID
                hallucination at the source. Requires the dock to be showing a
                cache-sourced render (an applied slice / a pushed scope);
                otherwise it returns an actionable error.
              * render_spec=<blob> (a full render-spec object, OR a JSON string
                of one): the FALLBACK paste path. The dock's '\u2318 focus'
                button copies exactly this blob (the current scope + the
                selected row folded in as its `focus` field); a human can hand
                it to the agent to reproduce that focused view without a
                WebSocket round trip. The server deserializes it and applies
                UUID prefix-grace to every UUID it carries (root + the focus
                triple) before the exact occurrence-match, so a slightly-
                drifted pasted UUID still resolves.
            (render_spec REPLACED the older bare `focus` triple argument: a row
            triple is simply the `focus` FIELD of a spec blob, so the blob form
            subsumes it and the primary "modal" path removes the need to type
            it at all.)

            AGENT VIEW OVERRIDES over a render_spec (TRI-STATE). By default a
            render_spec render shows the agent EXACTLY what the human is
            looking at in the modal. But the agent MAY override the VIEW knobs
            of that view -- as_markdown / headings_only / sort_by /
            sort_direction / since -- and the override applies for BOTH the
            "modal" and pasted-blob forms. as_markdown / headings_only are
            TRI-STATE here: leave them unset (None) to inherit the modal's own
            view, or pass an explicit value to override. THE MOTIVATING USE
            CASE: after viewing a clicked modal row, re-call with
            render_spec="modal", as_markdown=False, headings_only=True to get a
            compact bracketed {UUID <-> title} table for EXACTLY the focused
            subtree -- the occurrence-exact handles you need to tag/edit those
            nodes. GUARDS (loud): when the modal view is FOCUSED on a clicked
            row, a sort override or a since override is REJECTED (sorting/
            windowing a single option-Y row is ill-defined -- re-root the modal
            at that subtree instead); a window `since` still needs a
            created/modified sort, and since='curated' still needs a
            slice-group scope.

    Returns:
        When output_file is None: Minimal in-memory preview with only
            preview_tree (or preview_markdown when as_markdown=True) +
            basic stats (no full JSON node tree).
        When output_file is provided: Compact summary with the written file
            path(s) and stats.
    """
    # TRI-STATE view knobs (as_markdown / headings_only default to None at the
    # signature). For the render_spec path, None = 'inherit what the docked
    # modal is showing'; a value = an explicit agent override. For EVERY OTHER
    # path (live-DOM / slice_group / root_uuid / push), None must resolve to
    # the historical defaults (as_markdown=True, headings_only=False) so those
    # paths behave byte-for-byte as before. We compute the effective values
    # ONCE here and use them everywhere below; the render_spec block (which
    # runs first and returns) reads the RAW tri-state args instead, forwarding
    # them as ov_* overrides.
    #
    # sort_direction has a plain "asc" default (not None), so 'was it
    # explicitly set?' is undecidable on its own -- we treat it as an override
    # ONLY when sort_by was also supplied (a direction with no sort_by is
    # meaningless), which collapses the ambiguity cleanly for the render_spec
    # override.
    _sort_direction_explicit = sort_by is not None
    # Preserve the RAW tri-state values for the render_spec override path
    # (which needs None to mean 'inherit'); the effective coercion below is for
    # every other path.
    _ov_as_markdown = as_markdown
    _ov_headings_only = headings_only
    as_markdown = True if as_markdown is None else bool(as_markdown)
    headings_only = False if headings_only is None else bool(headings_only)

    # RENDER_SPEC dispatch (the 'GLIMPSE the docked modal' surface). This ONE
    # argument does DOUBLE DUTY and, when present, SHORT-CIRCUITS every other
    # scope arg below (it fully specifies the render on its own):
    #
    #   * render_spec="modal"  -> the PRIMARY, one-call 'GLIMPSE exactly what
    #     I'm looking at in the docked Markdown modal' path. The server issues
    #     ONE Direction-A WS query to the target tab (get_current_modal_render_
    #     spec); the tab answers with its OWN current dock scope + selected-row
    #     focus (from dockedSliceContext.render_spec + the selected row). The
    #     SERVER then deserializes + re-projects. The agent types ZERO UUIDs --
    #     which is the whole point: it eliminates focus-UUID hallucination at
    #     the source (the (b)-variant architecture). See _glimpse_read_modal.
    #
    #   * render_spec={...} (a dict) OR a JSON string of same -> the FALLBACK
    #     paste path: a full RenderProjectionSpec blob (scope + optional focus
    #     field), typically copied from the dock's '\u2318 focus' button and
    #     handed to the agent. The server deserializes it (from_render_spec_
    #     blob), applies UUID prefix-grace to every UUID it carries (root +
    #     focus triple), and re-projects. This is the ONLY path where the agent
    #     might carry UUIDs, so the grace step is the real safety net here.
    #
    # Both paths converge on the ONE RenderProjectionSpec object + the shared
    # _glimpse_dispatch_spec, so a modal read and a pasted blob render through
    # the exact same helpers as an explicit-arg GLIMPSE -- no second renderer,
    # no client-string round-trip through the server (the Python composer stays
    # the sole renderer). render_spec REPLACED the older bare `focus` triple
    # arg (a row triple is just the `focus` FIELD of a spec blob, so the dict
    # form subsumes it); there is intentionally exactly ONE new argument.
    if render_spec is not None and render_spec != "":
        # Sentinel string -> the WS modal-read path. The agent's TRI-STATE view
        # knobs (None = inherit what the modal shows) are forwarded as ov_*
        # overrides; _glimpse_read_modal applies them + the LOUD guards via the
        # ONE shared seam before dispatch.
        if isinstance(render_spec, str) and render_spec.strip().lower() == "modal":
            _mr = await _glimpse_read_modal(
                output_file=output_file,
                target_tab=target_tab,
                ov_as_markdown=_ov_as_markdown,
                ov_headings_only=_ov_headings_only,
                ov_sort_by=sort_by,
                ov_sort_direction=(
                    sort_direction if _sort_direction_explicit else None
                ),
                ov_since=since,
            )
            return _shape_glimpse_family_return(_mr, output_file=output_file, headings_only=headings_only)
        # Otherwise it is a full spec blob: a dict, or a JSON string of one
        # (an agent paste most naturally arrives as a JSON string). Parse a
        # string into a dict; a non-"modal" string that is not valid JSON is a
        # loud, actionable error rather than a silent mis-route.
        _blob = render_spec
        if isinstance(_blob, str):
            try:
                _blob = json.loads(_blob)
            except Exception:
                return {
                    "success": False,
                    "error": (
                        "render_spec must be the literal string 'modal' (read the "
                        "docked modal's current view), or a render-spec object / "
                        "JSON string of one (a pasted full spec). The value given "
                        "is neither 'modal' nor valid JSON."
                    ),
                }
        if not isinstance(_blob, dict):
            return {
                "success": False,
                "error": (
                    "render_spec must be 'modal', a render-spec object, or a JSON "
                    f"string of one; got {type(render_spec).__name__}."
                ),
            }
        _spec = RenderProjectionSpec.from_render_spec_blob(_blob)
        # UUID prefix-grace over the pasted spec's UUIDs (root + focus triple)
        # BEFORE the exact occurrence-match downstream -- the real hallucination
        # net for the paste path. Best-effort on a cache miss (downstream
        # helpers surface their own errors).
        try:
            _client = get_client()
            _all_nodes = _client._get_nodes_export_cache_nodes() or []
            _cache_by_id = {
                str(n["id"]): n for n in _all_nodes if isinstance(n, dict) and n.get("id")
            }
            _spec = _grace_resolve_spec_uuids(_spec, _cache_by_id)
        except Exception:
            pass
        # AGENT VIEW OVERRIDES + LOUD GUARDS -- the SAME shared seam the
        # "modal" path uses, so both render_spec sub-paths apply the tri-state
        # overrides and the focus/since guards identically. None = inherit the
        # pasted blob's own view knob.
        _spec, _paste_ov_err = _apply_modal_view_overrides_and_guard(
            _spec,
            as_markdown=_ov_as_markdown,
            headings_only=_ov_headings_only,
            sort_by=sort_by,
            sort_direction=(sort_direction if _sort_direction_explicit else None),
            since=since,
        )
        if _paste_ov_err is not None:
            return _paste_ov_err
        _br = await _glimpse_dispatch_spec(
            _spec, output_file=output_file, target_tab=target_tab
        )
        return _shape_glimpse_family_return(_br, output_file=output_file, headings_only=headings_only)

    # SERVER-SIDE SCOPE MODEL (the (slice_group, root_uuid) truth table). The
    # PRESENCE of one or both of these two optional args is exactly what makes
    # GLIMPSE server-side (cache-projected) rather than client-side (live-DOM):
    #   * root_uuid ONLY          -> RAW DUMP of the whole subtree (member_all;
    #                                no slice tags, no Phase 2/3/4).
    #   * slice_group ONLY        -> slice projection scoped to the group's
    #                                stored default root, using its tags/policy.
    #   * slice_group + root_uuid -> slice projection using the group's
    #                                tags/policy but SCOPED TO root_uuid (the
    #                                override root REPLACES the group's default
    #                                root). This is the 'run my <group> lens,
    #                                but rooted HERE' mode -- e.g. spotlight a
    #                                descendant of a suppression node. There is
    #                                DELIBERATELY no ancestor/containment check
    #                                between the two roots; any cache-present
    #                                node is a valid scope (a feature, not a
    #                                constraint).
    #   * NEITHER                 -> live-DOM GLIMPSE (the original path).
    # So the two args are no longer mutually exclusive -- 'both' is a
    # first-class mode, not an error. (Dispatch below routes each cell.)

    # PUSH-TO-MODAL guard. push_to_modal does not return the slice to the agent;
    # it COMMANDS the target tab to render into its docked Markdown modal (the
    # server-push twin of the human APPLY button). It needs a SERVER-SIDE SCOPE
    # to project -- i.e. a slice_group and/or a root_uuid. A BARE live-DOM push
    # (neither arg) has nothing to project, so it remains an error. The three
    # cache-scoped cells above are ALL valid push targets (the modal's
    # cache-render handler resolves the same (slice_group, root_uuid) truth
    # table server-side, so a root-only raw dump and a slice+override both push
    # cleanly through the ONE shared apply path the APPLY button uses).
    if push_to_modal and not slice_group and not root_uuid:
        return {
            "success": False,
            "error": (
                "push_to_modal requires a server-side SCOPE to project into the "
                "docked modal: pass slice_group=... (a named F8 slice), "
                "root_uuid=... (a raw-dump of a subtree), or BOTH (a slice lens "
                "scoped to an override root). A bare live-DOM GLIMPSE has "
                "nothing to apply -- omit push_to_modal for the live-DOM read."
            ),
        }

    # `since` GUARDS (applied before any dispatch) -- the CHEAP fail-fast layer.
    # The RULE SET (which form, does it require a sort, does it require a slice
    # group, is the token malformed) lives ONCE in the pure classifier
    # _classify_since_token, which the final apply_since_to_forest ALSO consults
    # -- so the two layers never re-decide, they only differ in WHEN they check
    # and WHICH dispatch fact each owns. This layer owns the ONE fact the pure
    # module cannot know: whether a slice_group is present (for curated). We
    # reject early -- before any WebSocket round-trip / cache projection / sort
    # -- so a bad combination fails loudly and cheaply. A new `since` value that
    # is purely a tail-selection rule (like item-count) inherits this guard for
    # free: classify reports its preconditions and the checks below react.
    _since_norm = since.strip().lower() if isinstance(since, str) and since.strip() else None
    if _since_norm is not None:
        _since_cls = _classify_since_token(since)
        if _since_cls["error"]:
            # Malformed token (bad 'last N' / unparseable window). Fail fast
            # with the classifier's own actionable message.
            return {"success": False, "error": _since_cls["error"]}
        if _since_cls["requires_sort"] and sort_by not in ("created", "modified"):
            return {
                "success": False,
                "error": (
                    "`since` requires an active sort (sort_by='created' or "
                    "'modified') to define each branch's date. Pass a sort_by "
                    "(and sort_direction, default 'asc'), use an item count "
                    "(since='last N', which needs no sort), or retry."
                ),
            }
        if _since_cls["requires_slice_group"] and not slice_group:
            return {
                "success": False,
                "error": (
                    "since='curated' (the new-since-last-curated curation cursor) "
                    "requires a slice_group -- it defines 'curated' as 'carries a "
                    "tag from this slice group'. It is meaningless on a live-DOM "
                    "or bare-root_uuid GLIMPSE. Pass slice_group=... with "
                    "since='curated', or use a time window (e.g. since='1w') or "
                    "an item count (e.g. since='last 10')."
                ),
            }

    # match_scope GUARD (SELECTION-stage scope knob). It is a PREDICATE concern,
    # so it is meaningful ONLY where the server evaluates a tag-membership
    # predicate -- i.e. the slice_group path (bare, +override-root, or pushed).
    # It is NOT meaningful for a live-DOM GLIMPSE (the human's expansion is the
    # selection; no server predicate) nor for a bare root_uuid RAW DUMP (every
    # descendant is admitted unconditionally). Rather than silently ignore a
    # 'name' request on those paths (a confusing no-op), reject it loudly. The
    # default 'name_and_note' is always fine everywhere (it is a no-op that
    # preserves prior behavior), so only a non-default value is gated.
    _match_scope = str(match_scope or "name_and_note").strip().lower()
    if _match_scope not in ("name", "name_and_note"):
        return {
            "success": False,
            "error": (
                f"Unknown match_scope {match_scope!r}; use 'name' (slice "
                "membership matches tags in the node TITLE only) or "
                "'name_and_note' (default -- match tags in title AND note body)."
            ),
        }
    if _match_scope == "name" and not slice_group:
        return {
            "success": False,
            "error": (
                "match_scope='name' is only meaningful for a slice_group GLIMPSE "
                "(its membership is tag-defined, so restricting the match to "
                "node TITLES has an effect). A live-DOM GLIMPSE selects by the "
                "human's expansion (no server tag predicate), and a bare "
                "root_uuid RAW DUMP includes every descendant unconditionally, "
                "so 'name' would be a silent no-op there. Pass slice_group=... "
                "with match_scope='name', or omit match_scope."
            ),
        }

    # descend_policy GUARD (STOP-RECURSION traversal policy). This is a
    # TRAVERSAL knob (how deep to walk), ORTHOGONAL to match_scope (a predicate
    # knob) and to the slice expand/suppress/deprecated OPERATION policy. In
    # v1 the only non-default value is 'stop_at_child_anchors': while projecting
    # a subtree, STOP descending at any descendant that carries an anchor tag
    # (emit the child anchor as a visible leaf signpost, do not recurse into
    # it). It is a property of a RAW-ROOT (root_uuid) projection -- 'list the
    # anchor points under here without diving into sub-anchors' -- so it is
    # gated to the bare root_uuid path: it is NOT meaningful for a live-DOM
    # GLIMPSE (the human's expansion is the selection) nor for a slice_group
    # (whose shape is tag-defined + Phase-2 policy). Rejecting it loudly on
    # those paths avoids a confusing silent no-op. 'all' (default) is the
    # ordinary full descent (byte-for-byte prior behavior) and is always fine.
    _descend_policy = str(descend_policy or "all").strip().lower()
    if _descend_policy not in ("all", "stop_at_child_anchors"):
        return {
            "success": False,
            "error": (
                f"Unknown descend_policy {descend_policy!r}; use 'all' (default "
                "-- descend fully) or 'stop_at_child_anchors' (emit a child "
                "anchor as a visible leaf but do not recurse into it)."
            ),
        }
    if _descend_policy == "stop_at_child_anchors" and not (root_uuid or slice_group):
        return {
            "success": False,
            "error": (
                "descend_policy='stop_at_child_anchors' is only meaningful for "
                "a server-side cache projection (root_uuid raw dump, slice_group, "
                "or slice_group+root_uuid override). A live-DOM GLIMPSE walks "
                "the human's expansion, so there is no server descent to bound. "
                "Pass root_uuid=... and/or slice_group=..., or omit it."
            ),
        }

    # PUSH-TO-MODAL dispatch (any server-side scope; guarded above so at least
    # one of slice_group / root_uuid is present). Instead of RETURNING the
    # rendered content, command the target tab to render this scope into its
    # docked Markdown modal (server-push twin of the APPLY button), forwarding
    # BOTH scope args (so the combined slice+override-root mode pushes too) and
    # the AGENT-SUPPLIED sort as an explicit override. Short-circuits before the
    # content-returning cache paths below. match_scope is forwarded so a pushed
    # slice honors title-only membership too (the tab's cache-render handler
    # threads it into the same Phase-1 predicate). For a raw-dump push it is the
    # harmless default (guarded above: 'name' requires a slice_group).
    if push_to_modal and (slice_group or root_uuid):
        return await _glimpse_push_slice_to_modal(
            slice_group=slice_group,
            root_uuid=root_uuid,
            sort_by=sort_by,
            sort_direction=sort_direction,
            target_tab=target_tab,
            since=since,
            match_scope=_match_scope,
            # HEADINGS-ONLY forwarded EXPLICITLY from the GLIMPSE tool arg:
            # a server-initiated push carries its own headings_only in the
            # frame and NEVER inherits the tab's dock toggle.
            headings_only=headings_only,
            descend_policy=_descend_policy,
        )

    # SLICE-GROUP (cache-only) path: when a slice_group is supplied, GLIMPSE
    # sources its input from the /nodes-export cache instead of the live DOM.
    # This is the universal-GLIMPSE branch -- same composer, no expansion state.
    # When root_uuid is ALSO supplied it is the OVERRIDE ROOT (the group's
    # tags/policy scoped to root_uuid instead of the group's stored default
    # root) -- the combined mode. root_uuid_override=None (bare slice_group)
    # preserves byte-for-byte prior behavior.
    if slice_group:
        _sr = await _glimpse_slice_group_from_cache(
            slice_group=slice_group,
            as_markdown=as_markdown,
            output_file=output_file,
            sort_by=sort_by,
            sort_direction=sort_direction,
            target_tab=target_tab,
            headings_only=headings_only,
            since=since,
            root_uuid_override=root_uuid,
            match_scope=_match_scope,
            descend_policy=_descend_policy,
            # FOCUS is no longer an explicit GLIMPSE arg: a focused (per-row)
            # render arrives via render_spec ('modal' or a pasted blob), which
            # short-circuits above through _glimpse_dispatch_spec. An
            # explicit-arg slice_group GLIMPSE always renders the WHOLE slice.
            focus=None,
        )
        return _shape_glimpse_family_return(_sr, output_file=output_file, headings_only=headings_only)

    # BARE-root_uuid (cache-only RAW DUMP) path: project the COMPLETE subtree
    # under root_uuid from the cache -- no membership filter, no Phase 2/3, and
    # (by default) NO WebSocket at all. The pure SCRY-as-Markdown capability.
    # (Reached only when slice_group is absent; with a slice_group the branch
    # above owns root_uuid as the override root.)
    if root_uuid:
        # descend_policy='stop_at_child_anchors': build the STOP-RECURSION
        # boundary predicate from the LIVE anchor tags. Reading those tags is
        # the ONE config-read WS touch this mode needs, and it is done HERE at
        # the tool boundary (which already owns the WS grace-wait machinery)
        # so _glimpse_root_uuid_from_cache stays transport-free -- it just
        # receives a pre-built predicate. The anchor tags come from the SAME
        # _resolve_note_session_config the anchor tools use (note_session_tags,
        # a LIST -- the whole configured set is honored), so 'what is an
        # anchor' cannot drift. Default descend_policy='all' skips this
        # entirely (no WS touch -- byte-for-byte the prior raw-dump path).
        _boundary_predicate = None
        if _descend_policy == "stop_at_child_anchors":
            try:
                _anchor_tags, _gtags, _dparent, _reply = (
                    await _resolve_note_session_config(target_tab)
                )
            except Exception as e:  # noqa: BLE001
                return {
                    "success": False,
                    "error": (
                        "descend_policy='stop_at_child_anchors' needs the live "
                        f"anchor-tag config, which could not be read ({e}). "
                        "Open Workflowy (with the GLIMPSE extension connected) "
                        "and retry, or omit descend_policy."
                    ),
                }
            _boundary_predicate = build_anchor_boundary_predicate(
                _anchor_tags,
                local_postfixes=_local_anchor_postfixes_from_reply(_reply),
            )
        _rr = await _glimpse_root_uuid_from_cache(
            root_uuid=root_uuid,
            as_markdown=as_markdown,
            output_file=output_file,
            sort_by=sort_by,
            sort_direction=sort_direction,
            headings_only=headings_only,
            since=since,
            boundary_predicate=_boundary_predicate,
            # FOCUS is no longer an explicit GLIMPSE arg (see the slice_group
            # branch above): a focused per-row render arrives via render_spec
            # and short-circuits at the top. A bare root_uuid GLIMPSE renders
            # the WHOLE subtree.
            focus=None,
        )
        return _shape_glimpse_family_return(_rr, output_file=output_file, headings_only=headings_only)

    client = get_client()
    # Grace wait: if the Chrome extension's service worker is currently in
    # its idle-timeout window between dying and being rescued by the next
    # chrome.alarms fire (~30s cycle, ~0-2s typical reconnect latency once
    # alarm fires), wait up to 6s for the WebSocket to (re)connect before
    # falling back to the "WebSocket unavailable - use workflowy_scry"
    # error path. Reduces user-perceived dead-window from ~30s worst-case
    # to ~0s in nearly all real scenarios. The 6s ceiling is governed by
    # env var WORKFLOWY_GLIMPSE_WS_GRACE_S; default 6.0.
    import os as _os
    _grace_s = float(_os.getenv("WORKFLOWY_GLIMPSE_WS_GRACE_S", "6.0"))
    ws_conn, ws_queue = await get_ws_connection_with_grace_wait(
        max_wait_seconds=_grace_s,
    )

    # `since` for the LIVE-DOM path. The raw token is threaded straight through
    # to the client method, which applies it via the ONE shared orchestrator
    # apply_since_to_forest (glimpse_since_policy) -- the SAME entry point the
    # cache tail + the modal handlers use. That orchestrator owns form-detection
    # + the per-form sort rule, so item-count ('last N', no sort needed) works
    # here identically to the cache paths, and the window form's data-leading-
    # edge pivot is computed inside. Form B (curated) can never reach here (the
    # glimpse() guard rejects since='curated' without a slice_group, and
    # slice_group takes the cache branch). Malformed tokens were already
    # rejected by the fail-fast classifier guard above, so we simply forward.
    if _rate_limiter:
        await _rate_limiter.acquire()

    try:
        # Auto-resolve current zoom in the extension; no node_id passed here.
        result = await client.workflowy_glimpse(
            output_file=output_file,
            as_markdown=as_markdown,
            target_tab=target_tab,
            sort_by=sort_by,
            sort_direction=sort_direction,
            headings_only=headings_only,
            since=since,
            _ws_connection=ws_conn,
            _ws_queue=ws_queue,
        )
        if _rate_limiter:
            _rate_limiter.on_success()
        
        # AGENT-FACING OUTPUT CONTRACT (the ONE finalizer, shared with every
        # other GLIMPSE-family return + lightning_rod): Markdown mode -> the
        # raw preview_markdown STRING (real newlines, like read_text_file);
        # full/UUID mode -> preview_tree + useful metadata, with rows stripped
        # (and root/children also stripped for headings_only UUID-harvest);
        # output_file / errors -> unchanged. This REPLACES the old hand-built mini-payload here so the
        # live-DOM path shapes identically to the cache/modal paths. (The
        # live-DOM result never carries `rows`; the finalizer would drop it
        # anyway.) SCRY-to-disk (output_file is not None) still carries the
        # full JSON tree on disk only.
        return _shape_glimpse_family_return(result, output_file=output_file, headings_only=headings_only)
    except Exception as e:
        if _rate_limiter and hasattr(e, "__class__") and e.__class__.__name__ == "RateLimitError":
            _rate_limiter.on_rate_limit(getattr(e, "retry_after", None))
        raise


# @beacon[
#   id=note-sessions@_resolve_note_session_config,
#   slice_labels=nexus--note-sessions,nexus--glimpse-extension,nexus--config,ra-websocket,core-v1-keep,
#   kind=ast,
#   comment=Server helper: acquire the live WS peer (grace wait) and fetch the target tab's extension settings, returning normalized (note_session_tags, global_tags, default_parent). Fails loudly if no tab is reachable. Shared by both note-session MCP tools.
# ]
async def _resolve_note_session_config(target_tab: str | None):
    """Resolve live note-session config from the target Workflowy tab.

    Acquires the WS peer (with the same grace-wait GLIMPSE uses) and issues a
    Direction-A ``get_extension_settings`` request. Returns a tuple of
    ``(note_session_tags, global_tags, default_parent, raw_reply)``. Raises a
    clear error when no tab is reachable, so the tools fail loudly rather than
    guessing (per spec).

    NOTE: the LOCAL-anchor postfix list is NOT a positional tuple element (to
    avoid an arity change across every existing unpack site); it rides in
    ``raw_reply`` under ``note_session_local_postfixes`` and is read via the
    shared :func:`_local_anchor_postfixes_from_reply` helper wherever the
    boundary predicate / listing needs it. The raw reply is the single source
    of all tab config, so this keeps one source of truth without a fragile
    multi-site tuple-widening.
    """
    import os as _os

    client = get_client()
    _grace_s = float(_os.getenv("WORKFLOWY_GLIMPSE_WS_GRACE_S", "6.0"))
    ws_conn, ws_queue = await get_ws_connection_with_grace_wait(max_wait_seconds=_grace_s)
    if not (ws_conn and ws_queue):
        raise RuntimeError(
            "No live Workflowy tab is connected to the GLIMPSE broker, so the "
            "note-session configuration cannot be read. Open Workflowy in the "
            "browser (with the GLIMPSE extension connected) and retry."
        )
    reply = await client.get_extension_settings(
        ws_connection=ws_conn,
        ws_queue=ws_queue,
        target_tab=target_tab,
        # Anchor / canonical-tag config is SHARED across all tabs (it lives in
        # chrome.storage.sync, mirrored identically into every tab), so this
        # read is TAB-AGNOSTIC: any connected tab returns the same answer.
        # tab_optional=True tells the broker to pick a tab deterministically
        # under multi-tab when no target/star is given, instead of erroring
        # with 'ambiguous_browser_target' — the friction this fixes. An
        # explicit target_tab (when passed) is still honored; the zero-tab
        # case still fails loudly. (GLIMPSE/extract_dom does NOT set this and
        # remains tab-specific.)
        tab_optional=True,
    )
    note_session_tags = list(reply.get("note_session_tags") or [])
    global_tags = list(reply.get("global_tags") or [])
    default_parent = reply.get("default_note_sessions_parent") or None
    return note_session_tags, global_tags, default_parent, reply


# @beacon[
#   id=note-sessions@_local_anchor_postfixes_from_reply,
#   slice_labels=nexus--note-sessions,nexus--config,core-v1-keep,
#   kind=ast,
#   comment=Extract the configured LOCAL-anchor postfix word list from a get_extension_settings raw reply, defaulting to [DEFAULT_LOCAL_ANCHOR_POSTFIX] ('local') when absent/empty/malformed. The ONE server-side place the local-postfix default lives, so list_anchors and every build_anchor_boundary_predicate call site read locality vocabulary identically (no per-site defaulting, no drift). Rides in the raw reply (note_session_local_postfixes) rather than a widened _resolve_note_session_config tuple, to avoid an arity change across every existing unpack site.
# ]
def _local_anchor_postfixes_from_reply(reply: dict | None) -> list[str]:
    """Return the configured local-anchor postfix words from a settings reply.

    Reads ``note_session_local_postfixes`` from the ``get_extension_settings``
    raw reply. Each entry is trimmed and a single leading ``#`` stripped;
    empty / non-string entries are dropped; order-preserving de-dup. Falls back
    to ``[DEFAULT_LOCAL_ANCHOR_POSTFIX]`` (``['local']``) when the field is
    absent, empty, or contains no usable word -- so ``local=True`` on
    ``create_anchor`` and the ``is_local`` listing filter always have a
    meaningful postfix even against an older tab that predates this setting.

    This is the SINGLE server-side home for the local-postfix default; both
    the listing filter and every boundary-predicate call site read through it
    so the locality vocabulary can never drift between them.
    """
    raw = (reply or {}).get("note_session_local_postfixes")
    out: list[str] = []
    seen: set[str] = set()
    if isinstance(raw, (list, tuple)):
        for w in raw:
            if not isinstance(w, str):
                continue
            t = w.strip()
            if t.startswith("#"):
                t = t[1:].strip()
            if t and t not in seen:
                seen.add(t)
                out.append(t)
    if not out:
        return [DEFAULT_LOCAL_ANCHOR_POSTFIX]
    return out


# @beacon[
#   id=slice-groups@_resolve_slice_group_config,
#   slice_labels=f8-expand,nexus--config,nexus--glimpse-extension,ra-websocket,core-v1-keep,
#   kind=ast,
#   comment=Server helper for the slice-group MCP tools: acquire the live WS peer (grace wait) and read the target tab's LIVE slice-group config via client.get_slice_group_config -> returns (groups, active_id, postfixes_dict, global_never_expand, raw). Fails loudly if no tab. The server is the single settings reader (one source of truth), exactly like _resolve_note_session_config for anchors.
# ]
async def _resolve_slice_group_config(target_tab: str | None):
    """Resolve live slice-group config from the target Workflowy tab.

    Mirrors ``_resolve_note_session_config`` but for slice groups. Acquires
    the WS peer (grace wait) and issues the Direction-A
    ``get_slice_group_config`` read. Returns
    ``(groups, active_id, postfixes, global_never_expand, raw_reply)`` where
    ``groups`` is the canonical list of ``{id, name, prefixes, root_uuid,
    description}`` dicts, ``active_id`` is the active group's id (or None),
    and ``postfixes`` is ``{"auto_expand":..., "suppress":..., "deprecated":...}``
    read LIVE from the tab (never hardcoded). Raises a clear error when no tab
    is reachable, so the tools fail loudly.
    """
    import os as _os

    client = get_client()
    _grace_s = float(_os.getenv("WORKFLOWY_GLIMPSE_WS_GRACE_S", "6.0"))
    ws_conn, ws_queue = await get_ws_connection_with_grace_wait(max_wait_seconds=_grace_s)
    if not (ws_conn and ws_queue):
        raise RuntimeError(
            "No live Workflowy tab is connected to the GLIMPSE broker, so the "
            "slice-group configuration cannot be read. Open Workflowy in the "
            "browser (with the GLIMPSE extension connected) and retry."
        )
    reply = await client.get_slice_group_config(
        ws_connection=ws_conn,
        ws_queue=ws_queue,
        target_tab=target_tab,
        tab_optional=True,
    )
    groups = list(reply.get("expand_groups") or [])
    active_id = reply.get("active_group") or None
    postfixes = {
        "auto_expand": str(reply.get("f8_postfix_auto_expand") or "expand"),
        "suppress": str(reply.get("f8_postfix_suppress") or "suppress"),
        "deprecated": str(reply.get("f8_postfix_deprecated") or "deprecated"),
    }
    global_never = list(reply.get("f8_global_never_expand_tags") or [])
    return groups, active_id, postfixes, global_never, reply


def _slice_group_public_view(group: dict, active_id: str | None) -> dict:
    """Project one canonical group dict into the agent-facing record.

    Returns ``{id, name, description, tags, root_uuid, active}`` where ``tags``
    is the stored ``prefixes`` (canonical '#'-less base slice prefixes) and
    ``active`` reflects whether this is the active group. Stable shape shared
    by list_slice_groups / get_slice_group / create / update replies.
    """
    gid = str(group.get("id") or "")
    return {
        "id": gid,
        "name": group.get("name") or "",
        "description": group.get("description") or "",
        "tags": list(group.get("prefixes") or []),
        "root_uuid": group.get("root_uuid") or "",
        "active": bool(gid and active_id and gid == active_id),
    }


# @beacon[
#   id=slice-groups@_resolve_slice_group_id,
#   slice_labels=f8-expand,nexus--config,core-v1-keep,
#   kind=ast,
#   comment=Resolve an agent-supplied slice-group id against the in-hand groups list, with the SAME hallucinated-UUID prefix backtracking used everywhere else (anchor/snippet/SCRY) via the SHARED _resolve_uuid_with_prefix_fallback -- but with key_prefix='grp-' since group ids are 'grp-'+uuid4().hex (not in the /nodes-export cache; matched against the slice-group config instead). Returns (index, error_dict): exact id wins; else a UNIQUE prefix match is adopted silently; a MULTI prefix match returns an error with candidate ids; no match returns a not-found error. None error => index valid.
# ]
def _resolve_slice_group_id(groups: list[dict], supplied_id: str):
    """Resolve ``supplied_id`` to an index into ``groups`` (prefix-tolerant).

    Mirrors the cache-UUID hallucination tolerance the rest of the MCP surface
    has, but for slice-group ids (``grp-<uuid4hex>``), which live in the
    slice-group config rather than the /nodes-export cache. Order:
      1. EXACT id match -> that index.
      2. else SHARED ``_resolve_uuid_with_prefix_fallback`` (key_prefix='grp-')
         over a ``{id: group}`` map:
           * UNIQUE prefix match  -> adopt silently, return its index.
           * MULTI prefix match   -> return an error carrying colliding_ids.
           * no match             -> return a not-found error.
    Returns ``(index, error)``: on success ``(int, None)``; on failure
    ``(-1, {"success": False, "error": str, ...})``.
    """
    # DELIBERATE EXCLUSION (do NOT "fix" this onto resolve_uuid_like_node_handle):
    # this resolver shares the KERNEL (_resolve_uuid_with_prefix_fallback) but
    # NOT the Layer-1 WRAPPER. The Layer-1 wrapper's exact-hit check is against
    # the /nodes-export NODES cache; here we match slice-group ids against the
    # slice-group CONFIG map (`{id: group}`) with key_prefix='grp-'. A
    # grp-stripped id is not expected to exist in the nodes cache, so the
    # wrapper would be wrong here. Sharing the kernel (not the wrapper) is the
    # correct arrangement -- see the handle-resolution architecture note.
    from .client.api_client_nexus import _resolve_uuid_with_prefix_fallback

    sid = str(supplied_id or "")
    # 1. exact.
    for i, g in enumerate(groups):
        if str(g.get("id")) == sid:
            return i, None
    # 2. prefix-fallback over the in-hand groups (NOT the cache).
    by_id = {str(g.get("id")): g for g in groups if g.get("id")}
    fb = _resolve_uuid_with_prefix_fallback(sid, by_id, key_prefix="grp-")
    resolved = fb.get("resolved_uuid")
    if resolved:
        for i, g in enumerate(groups):
            if str(g.get("id")) == resolved:
                return i, None
    cands = fb.get("candidates") or []
    if cands:
        return -1, {
            "success": False,
            "error": (
                f"The slice-group id {sid!r} did not match exactly; its prefix "
                f"(first {fb.get('matched_prefix_len')} hex char(s)) matches "
                f"{len(cands)} groups. Retry with an exact group_id."
            ),
            "colliding_ids": [c.get("uuid") for c in cands],
        }
    return -1, {
        "success": False,
        "error": (
            f"No slice group with id {sid!r} (and no unique prefix match). "
            "Call list_slice_groups to get the current ids."
        ),
    }


# @beacon[
#   id=slice-groups@_resolve_slice_group_handle,
#   slice_labels=f8-expand,nexus--config,core-v1-keep,
#   kind=ast,
#   comment=Layer-1 shared slice-group HANDLE resolver ([ap:9QK4MV] refactor). Resolve an agent-supplied slice_group id-OR-NAME against an in-hand groups list, returning (group_dict|None, error|None). Wraps the small pure id/prefix primitive _resolve_slice_group_id (exact id -> unique 'grp-' prefix) and ADDS ONLY the case-insensitive whole-string NAME fallback that _glimpse_slice_group_from_cache and _glimpse_push_slice_to_modal previously copy-pasted verbatim: 1 name hit -> adopt; >1 -> a colliding_ids error (never auto-pick); 0 -> return the id-resolution error verbatim. Pure: no network/cache/I/O -- it matches the in-hand config list, exactly like the primitive. This is the ONE home for 'resolve a slice-group handle' so the two render/projection sites can never drift on the name-fallback wording or colliding-ids shape; a caller that already has the index (or wants the raw primitive) still uses _resolve_slice_group_id directly.
# ]
def _resolve_slice_group_handle(groups: list[dict], supplied: str):
    """Resolve a slice-group id-OR-name handle to its group dict.

    The Layer-1 shared resolver ([ap:9QK4MV] refactor). Wraps the pure
    id/prefix primitive :func:`_resolve_slice_group_id` (exact id, then a
    unique ``grp-`` prefix match) and adds ONLY the case-insensitive
    whole-string NAME fallback that ``_glimpse_slice_group_from_cache`` and
    ``_glimpse_push_slice_to_modal`` previously carried as byte-identical
    copy-paste. Resolution order:

      1. id kernel (:func:`_resolve_slice_group_id`): exact id -> unique
         ``grp-`` prefix. On success -> that group.
      2. else a case-insensitive, whitespace-trimmed, WHOLE-STRING match on
         the group ``name``:
           * exactly 1 hit  -> adopt that group.
           * more than 1    -> a ``colliding_ids`` error (NEVER auto-pick).
           * 0 hits         -> return the id-resolution error VERBATIM.

    Returns ``(group, error)``: on success ``(dict, None)``; on failure
    ``(None, {"success": False, "error": str, ...})``. PURE -- matches the
    in-hand ``groups`` list only; no network, no cache, no I/O.
    """
    idx, id_err = _resolve_slice_group_id(groups, supplied)
    if id_err is None:
        return groups[idx], None
    # Id (and prefix) resolution failed; try a unique case-insensitive name
    # match before giving up (the optional name fallback the two render sites
    # shared, verbatim).
    target_name = str(supplied or "").strip().lower()
    name_hits = [
        i for i, g in enumerate(groups)
        if str(g.get("name") or "").strip().lower() == target_name
    ]
    if len(name_hits) == 1:
        return groups[name_hits[0]], None
    if len(name_hits) > 1:
        return None, {
            "success": False,
            "error": (
                f"The slice-group name {supplied!r} matches "
                f"{len(name_hits)} groups; retry with an exact group_id."
            ),
            "colliding_ids": [str(groups[i].get("id")) for i in name_hits],
        }
    # Neither id nor name matched; return the id-resolution error verbatim.
    return None, id_err


# Tool: List Anchors
@mcp.tool(
    name="list_anchors",
    description=(
        "List all active anchors (durable, discoverable topic containers) "
        "with enough context to route a capture. A node is an anchor when "
        "its name's trailing tag region contains ANY configured anchor tag. "
        "Returns each anchor's full Workflowy path (root->node), its description "
        "(the node's note field, metadata-stripped), and ALL distinct #tags found "
        "in its descendants -- in Workflowy top-to-bottom visual order. Also returns "
        "the configured global tag list. Does NO selection filtering (the skill owns "
        "tag-selection policy). Reads the live anchor tag list from the target "
        "Workflowy tab; fails loudly if no tab is reachable."
    ),
)
# @beacon[
#   id=note-sessions@tool_list_note_sessions,
#   slice_labels=nexus--note-sessions,ra-websocket,nexus--tags,core-v1-keep,
#   kind=ast,
#   comment=MCP tool wrapper: resolve live config from the target tab, then delegate to client.list_note_sessions (cache walk + nested-priority DFS). Exposed publicly as 'list_anchors' (anchor = the user-facing name for what the internals still call note_session).
# ]
async def list_anchors(target_tab: str | None = None) -> dict:
    """Return all active anchors in Workflowy visual order.

    Args:
        target_tab: Optional Workflowy tab alias/endpoint_id to read config
            from when multiple tabs are connected (omit for the single-tab
            case; the broker auto-selects).
    """
    client = get_client()
    try:
        note_session_tags, global_tags, _default_parent, _reply = (
            await _resolve_note_session_config(target_tab)
        )
        result = await client.list_note_sessions(
            note_session_tags=note_session_tags,
            global_tags=global_tags,
            # LOCAL-anchor postfixes come from the SAME raw reply via the ONE
            # shared extractor, so listing recognizes/excludes local anchors
            # with exactly the vocabulary the descendants-boundary predicate
            # uses (no drift).
            local_postfixes=_local_anchor_postfixes_from_reply(_reply),
        )
        return result
    except Exception as e:
        return {"success": False, "error": str(e)}


# Tool: List Canonical Tags
@mcp.tool(
    name="list_canonical_tags",
    description=(
        "List the user's canonical tag set -- the curated tag vocabulary used "
        "as a HINT for dialect/vocabulary when routing captures (e.g. by the "
        "Anchor skill). Returns the configured global tags (and the configured "
        "anchor tags). Reads SHARED cross-tab extension config, so it is "
        "TAB-AGNOSTIC: with multiple Workflowy tabs connected and no tab "
        "specified, it does NOT error -- the broker picks any connected tab "
        "(every tab returns identical config). Fails loudly only when NO tab "
        "is reachable. target_tab is accepted but rarely needed."
    ),
)
# @beacon[
#   id=note-sessions@tool_list_canonical_tags,
#   slice_labels=nexus--note-sessions,ra-websocket,nexus--tags,core-v1-keep,
#   kind=ast,
#   comment=MCP tool: return the user's canonical/global tag vocabulary (a routing HINT, not a constraint) read from SHARED cross-tab extension config via the tab-agnostic _resolve_note_session_config path. Tab-agnostic by design — never errors under multi-tab; only fails when no tab is reachable.
# ]
async def list_canonical_tags(target_tab: str | None = None) -> dict:
    """Return the user's canonical tag set (global tags + anchor tags).

    The canonical tags live in the browser extension's SHARED chrome.storage
    config (mirrored identically into every tab), so this read is tab-agnostic:
    any connected tab answers identically. Unlike GLIMPSE, it therefore never
    forces the caller to disambiguate among multiple tabs -- the broker picks
    one deterministically when none is specified.

    Args:
        target_tab: Optional Workflowy tab alias/endpoint_id. Rarely needed
            (the config is identical across tabs); omit for the common case.
    """
    try:
        anchor_tags, global_tags, _default_parent, _reply = (
            await _resolve_note_session_config(target_tab)
        )
        return {
            "success": True,
            "canonical_tags": list(global_tags),
            "global_tags": list(global_tags),
            "anchor_tags": list(anchor_tags),
            "canonical_tag_count": len(global_tags),
        }
    except Exception as e:
        return {"success": False, "error": str(e)}


# Tool: Create Anchor
@mcp.tool(
    name="create_anchor",
    description=(
        "Create ONE anchor node -- a durable, discoverable topic container "
        "(a plain Workflowy node: no children, no metadata block). No UUID required "
        "(the extension supplies a default parent). No anchor tag required (defaults "
        "to the FIRST configured anchor tag). The node NAME is the topic phrase "
        "(`description`, which must NOT contain the words 'note session'); the node "
        "NOTE is `detail`. Tags (anchor tag(s) + any extra_tags) are appended to the "
        "end of the name. Reads the live default parent + anchor tag from the "
        "target Workflowy tab; fails loudly if neither a passed parent_uuid nor a "
        "reachable default is available (never silently falls back to a root). "
        "An explicitly-passed parent_uuid may be a Workflowy UUID (exact or a unique "
        "prefix) OR an [ap:CORE] anchor-point handle (not a source-code symbol slot) "
        "-- so a nested anchor can be created under a specific anchor POINT by its "
        "AP-ID. Set local=true to create a LOCAL anchor: the FIRST configured local "
        "postfix (default 'local') is appended to the anchor tag (e.g. #wfy-ns--local), "
        "so the anchor still NESTS and still bounds a descendants GLIMPSE but is HIDDEN "
        "from the top-level list_anchors enumeration -- ideal for sub-anchors that only "
        "matter inside their parent. Refuses to create an anchor directly under a Cartographer FOLDER node, or "
        "inside a NON-Markdown (e.g. .py/.js) mapped file (which cannot be persisted "
        "back to disk); inside a Markdown file is allowed with an F12+3 advisory."
    ),
)
# @beacon[
#   id=note-sessions@tool_create_note_session,
#   slice_labels=nexus--note-sessions,ra-websocket,nexus--tags,core-v1-keep,
#   kind=ast,
#   comment=MCP tool wrapper: resolve default parent + anchor tag(s) from the target tab when not passed, then delegate to client.create_note_session (single ETCH). Fails loudly with no silent root fallback. local=True -> resolve the FIRST configured local postfix (via _local_anchor_postfixes_from_reply) and pass it as local_postfix so the anchor tag becomes base--local (a LOCAL anchor: hidden from list_anchors but still a descendants boundary). Exposed publicly as 'create_anchor' with exposed kwarg anchor_tag (internals still say note_session / session_tags).
# ]
async def create_anchor(
    description: str,
    detail: str,
    parent_uuid: str | None = None,
    anchor_tag: str | list[str] | None = None,
    extra_tags: list[str] | None = None,
    local: bool = False,
    target_tab: str | None = None,
) -> dict:
    """Create a single anchor node.

    Args:
        description: Short/medium topic phrase -> becomes the node NAME. Must
            NOT contain the literal words "note session".
        detail: 1-2 sentence description -> becomes the node NOTE.
        parent_uuid: Optional parent UUID. When omitted, the configured default
            anchors parent (from the target tab) is used.
        anchor_tag: Optional anchor tag (or list). When omitted, the FIRST
            configured anchor tag is used.
        extra_tags: Optional additional non-anchor tags.
        local: When True, create a LOCAL anchor -- the FIRST configured local
            postfix (default 'local') is appended to the anchor tag
            (e.g. #wfy-ns--local). A local anchor is a fully-real anchor (it
            nests and still bounds a `descendants` GLIMPSE) that is HIDDEN from
            the top-level list_anchors enumeration. Defaults to False (an
            ordinary GLOBAL anchor).
        target_tab: Optional Workflowy tab alias/endpoint_id (omit for single-tab).
    """
    client = get_client()
    try:
        cfg_tags, _global_tags, default_parent, _reply = (
            await _resolve_note_session_config(target_tab)
        )

        # Resolve parent: explicit arg wins; else the configured default; else
        # fail loudly (NEVER silently fall back to a root).
        resolved_parent = (parent_uuid or "").strip() or (default_parent or "").strip()
        # When the parent came from the EXPLICIT arg, resolve it as a generic
        # node handle (UUID / unique prefix / [ap:CORE] AP-ID; NO symbol) so an
        # anchor can be created under a specific anchor POINT by its AP-ID, not
        # just a raw UUID. The configured DEFAULT parent is already a canonical
        # UUID from live config, so we only resolve the user-supplied value.
        if (parent_uuid or "").strip():
            resolved_parent = await _resolve_generic_node_handle(
                resolved_parent, label="create_anchor (parent_uuid)"
            )
        if not resolved_parent:
            return {
                "success": False,
                "error": (
                    "No parent_uuid passed and no default anchors parent is "
                    "configured/reachable. Set the default parent in the extension "
                    "options, or pass parent_uuid explicitly."
                ),
            }

        # Resolve anchor tag(s): the exposed `anchor_tag` arg wins; else the
        # FIRST configured anchor tag. (Cut the rename off here: from this point
        # the value flows on under the internal name `session_tags`.)
        if anchor_tag is None:
            session_tags = cfg_tags[:1]
        elif isinstance(anchor_tag, str):
            session_tags = [anchor_tag]
        else:
            session_tags = list(anchor_tag)
        if not session_tags:
            return {
                "success": False,
                "error": (
                    "No anchor tag passed and no anchor tag is configured "
                    "on the target tab."
                ),
            }

        # Guard the user-facing terminology rule: never let the literal words
        # 'note session' leak into the node NAME (the tag alone defines it).
        if "note session" in (description or "").lower():
            return {
                "success": False,
                "error": (
                    "description must not contain the words 'note session' -- the "
                    "node name is the TOPIC; the tag alone marks it as an anchor."
                ),
            }

        # LOCAL anchor: resolve the FIRST configured local postfix (via the ONE
        # shared extractor over the SAME raw reply -- so create and
        # list/boundary share one locality vocabulary) and pass it down; the
        # client appends it to the anchor tag(s) only. local=False -> None ->
        # an ordinary global anchor (byte-for-byte the prior behavior).
        local_postfix = (
            _local_anchor_postfixes_from_reply(_reply)[0] if local else None
        )

        result = await client.create_note_session(
            parent_uuid=resolved_parent,
            description=description,
            detail=detail,
            session_tags=session_tags,
            extra_tags=list(extra_tags or []),
            local_postfix=local_postfix,
        )
        return result
    except Exception as e:
        return {"success": False, "error": str(e)}


# Tool: Update Anchor
@mcp.tool(
    name="update_anchor",
    description=(
        "Edit an existing anchor: rename its TOPIC and/or replace its "
        "DESCRIPTION. `node_id` identifies the anchor (from list_anchors) and may be "
        "a Workflowy UUID (exact or a unique prefix) OR an [ap:CORE] anchor-point "
        "handle (not a source-code symbol slot); an ambiguous handle returns a "
        "disambiguation list and edits nothing. "
        "`description` (optional) becomes the new node NAME's topic text — the "
        "trailing tag region (including the anchor tag) is preserved exactly; "
        "it must NOT contain the words 'note session'. `detail` (optional) replaces "
        "the node NOTE (the description) wholesale; omit it to leave the note — and "
        "any Cartographer metadata in it — untouched. At least one of description / "
        "detail is required. Refuses to edit a node that is not an anchor. This "
        "edits Workflowy ONLY and never reconciles disk; if the anchor lives inside "
        "a Cartographer-mapped subtree, the result includes a 'mapped_subtree_warning' "
        "— REPORT IT to the user so they can run F12+3 on that file at their leisure."
    ),
)
# @beacon[
#   id=note-sessions@tool_update_note_session,
#   slice_labels=nexus--note-sessions,ra-websocket,nexus--tags,core-v1-keep,
#   kind=ast,
#   comment=MCP tool wrapper: resolve live anchor tags from the target tab, guard the 'note session' terminology rule, then delegate to client.update_note_session (rename base name preserving tags / replace note; mapped-subtree advisory surfaced for the agent to report). Exposed publicly as 'update_anchor' (internals still say note_session).
# ]
async def update_anchor(
    node_id: str,
    description: str | None = None,
    detail: str | None = None,
    target_tab: str | None = None,
) -> dict:
    """Rename and/or re-describe an existing anchor.

    Args:
        node_id: The anchor node's UUID (from list_anchors).
        description: Optional new TOPIC text -> the node NAME (trailing tags
            preserved byte-for-byte). Must NOT contain the words "note session".
        detail: Optional new DESCRIPTION -> the node NOTE (full replace). Omit
            to leave the note (and any metadata in it) untouched.
        target_tab: Optional Workflowy tab alias/endpoint_id (omit for single-tab).
    """
    client = get_client()
    try:
        if description is None and detail is None:
            return {
                "success": False,
                "error": "Provide at least one of description / detail to update.",
            }
        if description is not None and "note session" in description.lower():
            return {
                "success": False,
                "error": (
                    "description must not contain the words 'note session' -- the node "
                    "name is the TOPIC; the tag alone marks it as an anchor."
                ),
            }
        note_session_tags, _global_tags, _default_parent, _reply = (
            await _resolve_note_session_config(target_tab)
        )
        result = await client.update_note_session(
            node_id=node_id,
            note_session_tags=note_session_tags,
            description=description,
            detail=detail,
            # LOCAL anchors must be editable exactly like global ones: pass the
            # configured local postfixes (via the ONE shared extractor) so the
            # anchor-hood guard recognizes #wfy-ns--local as an anchor.
            local_postfixes=_local_anchor_postfixes_from_reply(_reply),
        )
        return result
    except Exception as e:
        return {"success": False, "error": str(e)}


# Tool: Add To Anchor (guarded capture wrapper around ETCH)
@mcp.tool(
    name="add_to_anchor",
    description=(
        "Capture one or more nodes UNDER an anchor (parent_uuid). A thin guarded "
        "wrapper around workflowy_etch: it etches your nodes exactly like ETCH, but "
        "FIRST verifies the target is a safe home for content -- it REFUSES a "
        "Cartographer FOLDER node and a NON-Markdown mapped file (e.g. .py/.js, or "
        "inside one), because content there cannot be persisted back to disk (F12+3 "
        "is Markdown-only) and would be wiped on the next F12+1. An unmapped node "
        "(the normal anchor case) is allowed; inside a Markdown file is allowed with "
        "an F12+3 advisory. `nodes` is the standard ETCH payload: a list of "
        "{name, note?, children?} objects (NOT stringified). Capture is "
        "dialect-neutral -- the anchor's dialect (todo / note / brainstorm / draft / "
        "topic / ...) is inferred by you from the anchor, not imposed here. Use this "
        "instead of raw workflowy_etch when capturing into an anchor; use ETCH "
        "directly only for non-anchor structural node creation. parent_uuid may be a "
        "Workflowy UUID (exact or a unique prefix) OR an [ap:CORE] anchor-point "
        "handle -- so you can capture under a specific anchor POINT / descendant by "
        "its AP-ID, not just a top-level anchor container (it is NOT a source-code "
        "symbol slot). An ambiguous or unresolved handle captures nothing and fails "
        "loudly. OPTIONAL `tags`: slice-group tag(s) to apply to the CREATED "
        "TOP-LEVEL ROOT node(s) in ONE call -- the built-in replacement for the old "
        "'add_to_anchor then a separate workflowy_add_tag' two-step (so you never "
        "forget the follow-up). Tags may be passed with or without a leading '#' and "
        "are merged via the same primitive workflowy_add_tag uses (name-embedded "
        "tags dedup cleanly). Only the top-level ROOTS are tagged, never their "
        "descendants. AUTO-EXPAND POSTFIX: a root that HAS descendants (a real tree, "
        "not a lone leaf) gets the per-family auto-expand postfix (e.g. '--expand') "
        "appended so its whole subtree surfaces in the slice group; a single bare "
        "leaf skips it. The postfix rule runs independently per tag family and "
        "leaves a family alone if any of its tags already carries a recognized "
        "postfix (don't-clobber). Applying `tags` reads the live postfix config from "
        "a connected Workflowy tab and FAILS LOUDLY if none is reachable (it never "
        "guesses a postfix). Omit `tags` for a plain capture."
    ),
)
# @beacon[
#   id=note-sessions@tool_add_to_anchor,
#   role=⚡ add_to_anchor(parent_uuid: str, nodes),
#   slice_labels=nexus--note-sessions,nexus--capture-curation,core-v1-keep,
#   kind=ast,
#   comment=MCP tool wrapper: delegate to client.add_to_anchor (placement-guarded ETCH). The guard (folder + non-Markdown-file rejection) is the only value-add over workflowy_etch; dialect-neutral capture primitive for anchors.
# ]
async def add_to_anchor(
    parent_uuid: str,
    nodes: list[dict] | str,
    tags: list[str] | None = None,
    target_tab: str | None = None,
) -> dict:
    """Capture node(s) under an anchor, guarded against bad placement.

    Args:
        parent_uuid: UUID of the anchor (or any node) to capture under.
        nodes: Standard ETCH payload -- a list of {name, note?, children?}
            objects (or a stringified JSON of same).
        tags: OPTIONAL slice-group tag(s) to apply to the CREATED TOP-LEVEL
            ROOT node(s) -- the convenience that replaces the manual
            'add_to_anchor then a follow-up workflowy_add_tag' two-step. Each
            tag may be passed with or without a leading '#'. Applied via the
            same tag-merge primitive workflowy_add_tag uses, so tags already
            embedded in a node's NAME dedup cleanly. TWO behaviors to know:
            (1) Only the top-level ROOT nodes of the etched forest are tagged
            -- never their descendants/leaves. (2) AUTO-EXPAND POSTFIX: for any
            root that HAS descendants (a real tree, not a bare leaf), the
            per-family auto-expand postfix (e.g. '--expand') is appended so the
            whole subtree surfaces in the slice group rather than a lone tagged
            root with an invisible body; a single bare-leaf capture skips the
            postfix. The postfix rule runs INDEPENDENTLY per tag family and
            leaves a family untouched if any of its tags already carries a
            recognized postfix (don't-clobber). Pass None/[] to add no tags
            (the plain capture). NOTE: applying tags requires reading the live
            postfix config from a connected Workflowy tab; if no tab is
            reachable this FAILS LOUDLY rather than guessing a postfix.
        target_tab: Optional Workflowy tab alias/endpoint_id used ONLY to read
            the live postfix config when `tags` is given (omit for single-tab).

    Refuses a FOLDER or NON-Markdown mapped-file target (unpersistable via
    F12+3); allows unmapped and Markdown-file targets (the latter with a
    mapped_subtree_warning advising F12+3). Returns whatever ETCH returns,
    plus a `tags_applied` block when `tags` were applied.
    """
    client = get_client()
    try:
        want_tags = [str(t) for t in (tags or []) if str(t or "").strip()]
        auto_expand_postfix: str | None = None
        postfix_words: list[str] | None = None
        if want_tags:
            # Resolve the LIVE postfix config so the auto-expand postfix + the
            # recognized-postfix detection use the user's ACTUAL configured
            # words -- never a hardcoded guess. Fails loudly (no tab) exactly
            # like the other anchor/slice-group tools, per the 'don't guess
            # postfixes; fail loud on transport trouble' ruling.
            _groups, _active, postfixes, _never, _raw = (
                await _resolve_slice_group_config(target_tab)
            )
            auto_expand_postfix = postfixes.get("auto_expand") or "expand"
            # The recognized-postfix SET (auto_expand + suppress + deprecated)
            # so the don't-clobber detection sees every configured postfix.
            postfix_words = [
                w for w in (
                    postfixes.get("auto_expand"),
                    postfixes.get("suppress"),
                    postfixes.get("deprecated"),
                ) if w
            ]
        return await client.add_to_anchor(
            parent_uuid=parent_uuid,
            nodes=nodes,
            tags=want_tags,
            auto_expand_postfix=auto_expand_postfix,
            postfix_words=postfix_words,
        )
    except Exception as e:
        return {"success": False, "error": str(e)}


# Tool: GLIMPSE FULL (Force API Fetch)
@mcp.tool(
    name="workflowy_scry",
    description=(
        "Load entire node tree via API (bypass WebSocket). Use when Key Files "
        "doesn't have parent UUID for ETCH, or when Dan wants complete tree "
        "regardless of expansion state. node_id may be a Workflowy UUID (exact or a "
        "unique prefix) OR an [ap:CORE] anchor-point handle (not a source-code "
        "symbol slot); an ambiguous handle returns a disambiguation list."
    )
)
# @beacon[
#   id=auto-beacon@scry-ktij,
#   role=⚡ scry(node_id: str, depth, size_limit: int, output_file),
#   slice_labels=nexus--glimpse-extension,core-v1-keep,
#   kind=ast,
# ]
async def scry(
    node_id: str,
    depth: int | None = None,
    size_limit: int = 1000,
    output_file: str | None = None,
) -> dict:
    """Load a Workflowy subtree by UUID via full API fetch.

    SCRY command - the UUID-targeted complement to GLIMPSE.

    Unlike ``glimpse``, which reads what the user is currently zoomed into
    via the Chrome/Electron extension's DOM walk, ``scry`` takes a specific
    Workflowy UUID and fetches that subtree directly from the Workflowy
    API, independent of the user's current zoom or expansion state. Use
    this when you need to inspect a known subtree without disturbing the
    user's view, or when the agent needs to look at part of the tree the
    user has not expanded.

    Args:
        node_id: Root node UUID to read from.
        depth: Maximum depth to traverse (1=direct children only,
            2=two levels, None=full tree).
        size_limit: Maximum number of nodes to return (default 1000,
            raises error if exceeded).
        output_file: Optional absolute path; if provided, write the
            result to disk.

    Returns:
        Structured subtree dict with ``_source="api"``.
    """
    client = get_client()

    if _rate_limiter:
        await _rate_limiter.acquire()

    try:
        result = await client.workflowy_scry(
            node_id,
            depth=depth,
            size_limit=size_limit,
            output_file=output_file,
        )
        if _rate_limiter:
            _rate_limiter.on_success()
        return result
    except Exception as e:
        if _rate_limiter and hasattr(e, "__class__") and e.__class__.__name__ == "RateLimitError":
            _rate_limiter.on_rate_limit(getattr(e, "retry_after", None))
        raise


# Tool: LIGHTNING ROD (temporary/in-memory slice selection)
@mcp.tool(
    name="lightning_rod",
    description=(
        "Temporary, in-memory, agent-side slice over ANY Workflowy UUID root, "
        "projected from the /nodes-export cache (no live expansion, no slice-group "
        "setup). ONE tool, three modes: 'gather' returns the tags found under a "
        "root; 'render_tags' renders the subtree filtered to a supplied tag set "
        "(prefix-family matching); 'render_search' renders the subtree filtered by "
        "a free-text or regex query. Like a slice group but disposable and "
        "discovered on the fly."
    )
)
# @beacon[
#   id=lightning-rod@lightning_rod_tool,
#   role=⚡ lightning_rod(mode, root_uuid, tags, query, query_mode, tag_match, as_markdown, sort_by, sort_direction, headings_only, since, output_file),
#   slice_labels=f8-expand,nexus--glimpse-extension,nexus--md-preview,core-v1-keep,
#   kind=ast,
#   comment=LIGHTNING ROD public MCP tool (net +1 tool). Thin wrapper over the internal _lightning_rod_from_cache orchestrator: rate-limit acquire, then dispatch. Three modes: gather (discover tags under a root -> feeds render_tags), render_tags (Option-B prefix-family tag filter, NO deprecation/suppress/expand semantics), render_search (shlex 'smart' boolean/glob OR 'regex' free-text filter). Cache-only; no WebSocket, no slice-group persistence, no Workflowy-UI. Shared render knobs mirror glimpse and flow through _render_cache_subtree_glimpse. since='curated' rejected (no slice tag set); live-GUI-sync never supported. The grammar docstring here is the AGENT-FACING interface (the caller is an LLM building the query from natural language, so it is small+explicit+deterministic with normative examples). PUSH-TO-MODAL (Aug 2026): push_to_modal=True + target_tab route through the SAME _glimpse_push_slice_to_modal channel the GLIMPSE tool uses (the 4th push scope cell -> apply_slice_in_dock carrying a `lightning` scope -> the ONE shared applySliceGroupIntoDock apply path), so a pushed Lightning Rod render is identical to a ribbon-triggered one; as_markdown/output_file are inapplicable to a push (returns a small ack, not content). This is the sanity-check proof that the cache-projection + push pipelines are truly universal: only the injected predicate differs.
# ]
async def lightning_rod(
    mode: str,
    root_uuid: str | None = None,
    tags: list[str] | None = None,
    query: str | None = None,
    query_mode: str = "smart",
    tag_match: str = "prefix",
    as_markdown: bool = True,
    sort_by: str | None = None,
    sort_direction: str = "asc",
    headings_only: bool = False,
    since: str | None = None,
    output_file: str | None = None,
    push_to_modal: bool = False,
    target_tab: str | None = None,
    match_scope: str = "name_and_note",
    descend_policy: str = "all",
    symbols: list[str] | None = None,
    root_uuids: list[str] | None = None,
    favor: str = "uuid",
) -> Any:
    """Temporary, in-memory slice over any UUID root (cache-projected).

    RETURN CONTRACT (the GLIMPSE-family agent-facing shape, via
    ``_shape_glimpse_family_return`` -- identical to ``glimpse``): a render
    mode in Markdown mode returns the RAW Markdown STRING; ``gather`` returns
    its RAW tag-outline STRING (byte-identical to the modal's Gather);
    full/UUID mode returns the structured dict with ``preview_tree`` PLUS the
    useful metadata (node_count, depth, _source, render_scope, ...), minus
    only the redundant ``rows`` content twin; ``output_file`` writes,
    ``push_to_modal`` acks, and error payloads return the structured dict
    unchanged. Hence the ``Any`` annotation (str | list | dict).

    LIGHTNING ROD - the disposable counterpart to a slice group. Point it at a
    Workflowy ``root_uuid`` and either discover the tags beneath it or render a
    filtered subtree, all straight from the /nodes-export cache through the
    SAME universal render pipeline GLIMPSE uses. No slice-group setup, no live
    Workflowy expansion, no UI - just "select under here, show me what matches."

    Args:
        mode: One of:
            * ``"gather"`` - return the sorted, de-duped set of tags found
              ANYWHERE (name or note) under ``root_uuid``. NO render. This is
              the discovery call: run it first, eyeball the tags, then pass the
              ones you want to ``render_tags``. Mirrors Workflowy's own #-tag
              autocomplete, but over any root and agent-side.
            * ``"render_tags"`` - render the subtree filtered to nodes carrying
              ANY of ``tags``. PREFIX-FAMILY matching: a stem like ``monitor``
              admits ``#monitor``, ``#monitor-dell``, ``#monitor-lg-4k`` (any
              extended hyphen segment), but NOT ``#monitorx``. There are
              deliberately NO deprecation/suppress/expand semantics - a tag is
              matched purely by family.
            * ``"render_search"`` - render the subtree filtered by ``query``.
            * ``"render_symbols"`` - DYNAMIC TAG-FREE BEACON SLICE. Render the
              subtree of the nodes named in ``symbols`` (a list of UUIDs
              and/or function/class/beacon names), resolved per-item
              (UUID-first, symbol-fallback). Scoped to ``root_uuids`` (single
              or list; REQUIRED for this mode). Suppressed subtrees
              (wfy-suppress) are dropped absolutely; ambiguous/unresolved/
              out-of-scope symbols are reported non-fatally (appended to the
              Markdown + a structured ``resolution_report``). Markdown-only.
              Its slurped docstrings/comments come from the cache's AST
              nodes, so the target file(s) must already be F12+1-mapped and
              the /nodes-export cache refreshed.
        root_uuid: The Workflowy node handle to scope the selection under: a UUID
            (exact or unique prefix) OR an [ap:CORE] anchor-point handle (NOT a
            source-code symbol; symbols belong in the `symbols` list for
            render_symbols). Required in v1 (a configurable
            default root is a planned future enhancement). For
            ``render_symbols``, prefer ``root_uuids`` (which also accepts a
            single-element list); a lone ``root_uuid`` is accepted there too.
        symbols: (render_symbols) The list of UUIDs and/or symbols
            (function/class/beacon names) to render. Each item is
            auto-classified per-item: UUID-first then symbol-fallback (or the
            reverse when ``favor='symbol'``). No per-item kind tag is needed;
            pass whatever handles you have. Typically emitted by a phase-1
            architect agent that read a larger slice.
        root_uuids: (render_symbols) One or more Workflowy node handles scoping
            the selection -- each root may be a UUID (exact or unique prefix) OR
            an [ap:CORE] anchor-point handle (NOT a source-code symbol). Every
            resolved symbol must live under at least one of these roots; the
            render's connective root is their lowest common ancestor. REQUIRED
            for render_symbols (no vault-wide no-root mode in v1). Roots must
            share a common ancestor (be within one tree); for genuinely disjoint
            trees, call render_symbols once per tree.
        favor: (render_symbols) ``"uuid"`` (default) or ``"symbol"`` -- which
            resolver to try FIRST when an item is ambiguous in shape. A
            UUID-shaped item is tried as a UUID first by default (near-zero
            false-classification risk); everything else tries the symbol
            resolver first.
        tags: (render_tags) The list of tag stems to filter by. Pass the ones
            you saw from a ``gather`` call (with or without a leading '#').
        query: (render_search) The search string. See ``query_mode``.
        query_mode: (render_search) ``"smart"`` (default) or ``"regex"``.
            SMART grammar (this is the interface you program against - examples
            are normative):
              * ``monitor dell``            -> contains BOTH terms (AND).
              * ``invoice OR receipt``      -> contains either (OR).
              * ``report -draft``           -> contains ``report``, NOT
                ``draft`` (leading ``-`` or ``!`` negates).
              * ``\"27 inch monitor\"``       -> that exact phrase (quotes).
              * ``inv*2026``                -> glob (``*`` / ``?`` wildcard).
              * ``invoice OR receipt -draft`` -> ``(invoice) OR (receipt AND
                NOT draft)``.
            All smart matching is case-insensitive substring/glob over each
            node's name + note. REGEX mode treats the whole ``query`` as a
            Python regex (case-insensitive, dotall) matched over name + note,
            e.g. ``query_mode='regex', query=r'inv\\d{4}'``.
        tag_match: (render_tags) ``"prefix"`` (default; the only mode in v1).
        match_scope: SELECTION-stage scope knob (applies to ALL THREE modes).
            ``"name_and_note"`` (default -- prior behavior): gather/filter match
            tags-or-text in each node's NAME (title) AND its NOTE body.
            ``"name"``: restrict the match to the node TITLE only -- gather
            harvests tags from titles only, render_tags matches title tags
            only, and render_search searches titles only (note bodies are
            never peeked). This is a pure SELECTION concern; it never touches
            any expansion/contraction policy (Lightning Rod has none anyway).
        as_markdown: Defaults True. Markdown pseudo-document output (metadata
            stripped); False returns the bracketed preview_tree with UUIDs.
        sort_by: None (natural order), ``"created"``, or ``"modified"`` - same
            semantics as ``glimpse``.
        sort_direction: ``"asc"`` (default) or ``"desc"``.
        headings_only: When True, drop note bodies (titles-only view).
        since: Recent-tail filter, same forms as ``glimpse`` EXCEPT
            ``"curated"`` (which is rejected - a Lightning Rod has no persisted
            slice tag set to define 'curated'). Item-count (``"last N"``, needs
            no sort) and time-window (``"1w"`` etc., needs a sort) are
            supported.
        output_file: Optional absolute path; with as_markdown=True writes a
            compact .md of the rendered slice.
        push_to_modal: Defaults False. When True, Lightning Rod does NOT return
            the rendered content to the agent; instead it COMMANDS the target
            Workflowy tab to render this selection straight into its docked
            Markdown modal -- the server-push twin of clicking the ribbon's
            Lightning Rod controls, and the exact same push channel
            ``glimpse(push_to_modal=True)`` uses for slices / raw dumps. All
            three modes push: ``render_tags`` / ``render_search`` render the
            filtered subtree as Markdown with a navigable tree-view; ``gather``
            renders the raw-text tag outline (its single root row). The
            selection flows through the ONE shared apply path
            (``apply_slice_in_dock`` -> ``applySliceGroupIntoDock`` ->
            ``displaySliceInDock``), so a pushed Lightning Rod render is
            identical to one triggered from the ribbon. ``as_markdown`` /
            ``output_file`` do NOT apply to a push (the dock is a rendered
            surface; there is no agent-facing return payload and no disk
            write). Returns a small ack (success + the pushed selection), not
            content.
        target_tab: Optional Workflowy tab alias / endpoint_id naming WHICH
            tab's dock to push into when ``push_to_modal=True`` and more than
            one tab is connected (omit for the single-tab case; ignored when
            not pushing). Same semantics as ``glimpse``'s ``target_tab``.

    Returns:
        gather: ``{success, root_uuid, mode, tags:[...], tag_count}``.
        render modes: the same shape as a cache-sourced ``glimpse``
            (``preview_markdown`` or ``preview_tree`` + stats), plus a
            ``render_scope`` describing the Lightning Rod selection.
        push_to_modal=True: a small ack (``{success, pushed_to_modal,
            lightning, root_uuid, ...}``), NOT content.
    """
    if _rate_limiter:
        await _rate_limiter.acquire()
    try:
        # PUSH-TO-MODAL: route through the SAME server-push channel the GLIMPSE
        # tool uses (the 4th scope cell). We do NOT render+return here; we
        # command the tab to render this Lightning Rod selection into its dock
        # via the shared apply path. root_uuid is REQUIRED (a Lightning Rod has
        # no default root); the push path re-validates mode/tags/query loudly.
        # as_markdown / output_file are inapplicable to a push (documented).
        if push_to_modal:
            _lmode = str(mode or "").strip().lower()
            # Build the mode-shaped opaque `lightning` selection for the push.
            # render_symbols carries symbols/root_uuids/favor (roots ride INSIDE
            # the selection; the server resolves them to the LCA + resolved-id
            # predicate via the shared _project_render_symbols_from_cache -- the
            # SAME core the MCP-return path uses, so push and return can't
            # drift). Every other mode carries tags/query/query_mode. The push
            # channel + tab-side dispatch + the (B) opaque-selection client are
            # now fully symbols-aware, so there is NO render_symbols push
            # rejection anymore (the former v1 placeholder is gone).
            if _lmode == "render_symbols":
                _lightning_push = {
                    "mode": "render_symbols",
                    "symbols": symbols or [],
                    "root_uuids": (
                        root_uuids
                        if root_uuids is not None
                        else ([root_uuid] if str(root_uuid or "").strip() else [])
                    ),
                    "favor": favor or "uuid",
                    "match_scope": match_scope,
                }
                # render_symbols roots itself via root_uuids; do NOT force the
                # top-level root_uuid (the push path requires a top-level root
                # only for the other lightning modes).
                _push_root = None
            else:
                _lightning_push = {
                    "mode": _lmode,
                    "tags": tags or [],
                    "query": query or "",
                    "query_mode": query_mode or "smart",
                    "match_scope": match_scope,
                }
                _push_root = root_uuid
            _push_res = await _glimpse_push_slice_to_modal(
                slice_group=None,
                root_uuid=_push_root,
                sort_by=sort_by,
                sort_direction=sort_direction,
                target_tab=target_tab,
                since=since,
                lightning=_lightning_push,
                match_scope=match_scope,
                # HEADINGS-ONLY forwarded EXPLICITLY from the lightning_rod
                # tool arg: a server-initiated Lightning Rod push carries its
                # own headings_only, never the tab's dock toggle.
                headings_only=headings_only,
                descend_policy=descend_policy,
            )
            if _rate_limiter:
                _rate_limiter.on_success()
            return _push_res
        result = await _lightning_rod_from_cache(
            mode=mode,
            root_uuid=root_uuid or "",
            tags=tags,
            query=query,
            query_mode=query_mode,
            tag_match=tag_match,
            as_markdown=as_markdown,
            output_file=output_file,
            sort_by=sort_by,
            sort_direction=sort_direction,
            headings_only=headings_only,
            since=since,
            match_scope=match_scope,
            descend_policy=descend_policy,
            symbols=symbols,
            root_uuids=root_uuids,
            favor=favor,
        )
        if _rate_limiter:
            _rate_limiter.on_success()
        # AGENT-FACING OUTPUT CONTRACT (the ONE shared finalizer, same as
        # GLIMPSE): a render mode's Markdown -> the raw preview_markdown
        # STRING; gather -> its raw preview_text tag outline (byte-identical to
        # the modal's Gather); full/UUID mode -> preview_tree + useful metadata,
        # with rows stripped (and root/children also stripped for headings_only
        # UUID-harvest); output_file / errors -> unchanged. (The push branch above already
        # returned its ack.)
        return _shape_glimpse_family_return(result, output_file=output_file, headings_only=headings_only)
    except Exception as e:
        if _rate_limiter and hasattr(e, "__class__") and e.__class__.__name__ == "RateLimitError":
            _rate_limiter.on_rate_limit(getattr(e, "retry_after", None))
        raise


# Tool: ETCH (Write Node Trees)
@mcp.tool(
    name="workflowy_etch",
    description=(
        "Create multiple nodes from JSON structure (no file intermediary). ETCH "
        "command for direct node creation. parent_id may be a Workflowy UUID (exact "
        "or a unique prefix) OR an [ap:CORE] anchor-point handle (not a source-code "
        "symbol slot); an ambiguous or unresolved handle creates nothing and fails "
        "loudly."
    )
)
# @beacon[
#   id=server@etch,
#   role=⚡ etch(parent_id: str, nodes, nodes_file),
#   slice_labels=nexus-core-v1,core-v1-keep,
#   kind=ast,
# ]
async def etch(
    parent_id: str,
    nodes: list[dict] | str | None = None,
    nodes_file: str | None = None,
) -> dict:
    """Create multiple nodes from JSON structure.

    ETCH command - append-only node creation (no UUIDs, no updates/moves,
    no deletes, no same-name skipping). It creates exactly the requested
    node tree under the parent.

    For destructive replacement or UUID-aware moves/updates, use a separate
    explicit operation/tool. ETCH never deletes existing Workflowy nodes.

    Args:
        parent_id: Parent UUID where nodes should be created
        nodes: List of node objects (NO UUIDs - just name/note/children)

    Returns:
        Dictionary with success status, nodes created, API call stats, and errors
    """
    client = get_client()

    # Resolve the parent handle at the boundary via the narrow generic-node
    # resolver (UUID / unique prefix / [ap:CORE] AP-ID; NO symbol) BEFORE
    # etching -- an ETCH parent is a plain Workflowy node, so a code-symbol slot
    # would be a footgun. Ambiguous/unresolved raises; the raw
    # client.workflowy_etch stays exact-UUID-only. (add_to_anchor already does
    # this for its guarded-capture parent; this brings raw ETCH to parity.)
    parent_id = await _resolve_generic_node_handle(parent_id, label="workflowy_etch")

    # Resolve nodes source: direct value or file-based
    payload_nodes: list[dict] | str | None = nodes
    used_nodes_file = False

    if nodes_file:
        try:
            with open(nodes_file, "r", encoding="utf-8") as f:
                payload_nodes = f.read()
            used_nodes_file = True
        except Exception as e:
            return {
                "success": False,
                "nodes_created": 0,
                "root_node_ids": [],
                "api_calls": 0,
                "retries": 0,
                "rate_limit_hits": 0,
                "errors": [
                    f"Failed to read nodes_file '{nodes_file}': {str(e)}",
                    "Hint: Ensure the path is correct and accessible from the MCP server",
                ],
            }
    elif isinstance(payload_nodes, str):
        # Agent convenience: if 'nodes' looks like a real JSON file path, try it as such.
        candidate = payload_nodes.strip()
        if os.path.exists(candidate) and candidate.lower().endswith(".json"):
            try:
                with open(candidate, "r", encoding="utf-8") as f:
                    payload_nodes = f.read()
                used_nodes_file = True
                nodes_file = candidate
                log_event(
                    f"workflowy_etch: treating 'nodes' string as nodes_file path -> {candidate}",
                    "ETCH",
                )
            except Exception as e:
                # Fall back to treating it as JSON; let the ETCH parser report a clear error
                log_event(
                    f"workflowy_etch: failed to read candidate nodes file '{candidate}': {e}",
                    "ETCH",
                )

    if payload_nodes is None:
        return {
            "success": False,
            "nodes_created": 0,
            "root_node_ids": [],
            "api_calls": 0,
            "retries": 0,
            "rate_limit_hits": 0,
            "errors": [
                "Missing ETCH payload: provide either 'nodes' (list or stringified JSON) or 'nodes_file' (path to JSON file)",
            ],
        }

    # Rate limiter handled within workflowy_etch method due to recursive operations

    try:
        result = await client.workflowy_etch(parent_id, payload_nodes)
        # Annotate result to show where nodes came from (helps debugging real-world agent usage)
        if used_nodes_file:
            result.setdefault("_source", {})["nodes_file"] = nodes_file
        return result
    except Exception as e:
        # Top-level exception capture
        return {
            "success": False,
            "nodes_created": 0,
            "root_node_ids": [],
            "api_calls": 0,
            "retries": 0,
            "rate_limit_hits": 0,
            "errors": [f"An unexpected error occurred: {str(e)}"]
        }


@mcp.tool(
    name="workflowy_etch_async",
    description="Start an async ETCH job (Workflowy node creation) and return a job_id for status polling.",
)
# @beacon[
#   id=server@etch_async,
#   role=⚡ etch_async(parent_id: str, nodes, nodes_file),
#   slice_labels=nexus-core-v1,core-v1-keep,
#   kind=ast,
# ]
async def etch_async(
    parent_id: str,
    nodes: list[dict] | str | None = None,
    nodes_file: str | None = None,
) -> dict:
    """Start ETCH as a background job and return a job_id."""
    client = get_client()

    # Resolve nodes source for the background job
    payload_nodes: list[dict] | str | None = nodes

    if nodes_file:
        try:
            with open(nodes_file, "r", encoding="utf-8") as f:
                payload_nodes = f.read()
        except Exception as e:
            return {
                "success": False,
                "error": f"Failed to read nodes_file '{nodes_file}': {str(e)}",
            }
    elif isinstance(payload_nodes, str):
        # Agent convenience: if 'nodes' looks like a real JSON file path, try it as such.
        candidate = payload_nodes.strip()
        if os.path.exists(candidate) and candidate.lower().endswith(".json"):
            try:
                with open(candidate, "r", encoding="utf-8") as f:
                    payload_nodes = f.read()
                nodes_file = candidate
                log_event(
                    f"workflowy_etch_async: treating 'nodes' string as nodes_file path -> {candidate}",
                    "ETCH_ASYNC",
                )
            except Exception as e:
                # Fall back to treating it as JSON; let the ETCH parser report a clear error
                log_event(
                    f"workflowy_etch_async: failed to read candidate nodes file '{candidate}': {e}",
                    "ETCH_ASYNC",
                )

    if payload_nodes is None:
        return {
            "success": False,
            "error": "Missing ETCH payload: provide either 'nodes' (list or stringified JSON) or 'nodes_file' (path to JSON file)",
        }

    async def run_etch(job_id: str) -> dict:  # job_id reserved for future logging
        # Forward both the resolved payload_nodes and the optional nodes_file
        # into the client. workflowy_etch itself knows how to handle:
        #   - list[dict] (already-parsed nodes)
        #   - stringified JSON
        #   - nodes_file path (object-with-nodes or raw string)
        return await client.workflowy_etch(
            parent_id=parent_id,
            nodes=payload_nodes,
            nodes_file=nodes_file,
        )

    payload = {
        "parent_id": parent_id,
        "nodes_file": nodes_file,
    }

    return await _start_background_job("etch", payload, run_etch)


# @beacon[
#   id=auto-beacon@_read_text_snippet_impl-lsln,
#   role=⚡ _read_text_snippet_impl(input_str: str, context: int),
#   slice_labels=nexus-md-header-path,ra-snippet-range,f9-f12-handlers,ra-reconcile,ra-read-text-snippet,core-v1-keep,
#   kind=ast,
# ]
async def _read_text_snippet_impl(
    input_str: str,
    context: int,
    *,
    explicit_uuid: bool = False,
) -> str:
    """Shared implementation for read_text_snippet and read_text_snippet_by_uuid.

    Routing:
    - explicit_uuid=False (read_text_snippet, auto mode): UUID-looking input
      goes to beacon_get_code_snippet; non-UUID-looking input is treated as a
      symbol and routed through read_text_snippet_by_symbol.
    - explicit_uuid=True (read_text_snippet_by_uuid): input is treated as a
      UUID first (via beacon_get_code_snippet, which includes prefix
      hallucination-tolerance). NEW: if that UUID resolution FAILS, we FALL
      BACK to the SAME symbol resolver used by the auto path, so an agent that
      accidentally passes a symbol name to the by-uuid tool (a mistake that
      became more likely as the agent instructions were trimmed) still gets a
      snippet. Only if the symbol fallback ALSO finds nothing do we raise --
      and then with a UUID-framed error, so the far end reads correctly for
      the entry point the caller actually used.

    This helper is intentionally the *only* place that talks to the
    underlying snippet-resolution helpers so that MCP tools never call
    each other directly (which breaks in some FastMCP environments).
    """
    client = get_client()
    candidate = (input_str or "").strip()

    # UUID vs symbol detection only in auto mode.
    is_likely_uuid = (
        len(candidate) >= 32
        and ("-" in candidate or len(candidate) == 32)
        and all(c in "0123456789abcdefABCDEF-" for c in candidate)
    )

    async def _snippet_by_symbol(sym: str) -> str:
        """Resolve ``sym`` to a snippet through the SHARED symbol pipeline.

        Delegates to the client-level ``read_text_snippet_by_symbol`` helper
        (NOT another MCP tool -- FunctionTool objects are not directly
        awaitable) and returns its ``snippet`` field. This is the auto-mode
        non-UUID path; on zero/multiple matches it raises exactly what
        read_text_snippet_by_symbol raises.
        """
        if _rate_limiter:
            await _rate_limiter.acquire()
        try:
            result_local = await client.read_text_snippet_by_symbol(
                symbol=sym,
                file_path=None,
                symbol_kind="auto",
                context=context,
            )
            if _rate_limiter:
                _rate_limiter.on_success()
        except Exception as e:  # noqa: BLE001
            if (
                _rate_limiter
                and hasattr(e, "__class__")
                and e.__class__.__name__ == "RateLimitError"
            ):
                _rate_limiter.on_rate_limit(getattr(e, "retry_after", None))
            raise
        if not isinstance(result_local, dict):
            raise RuntimeError("Unexpected result from read_text_snippet_by_symbol")
        snippet_local = result_local.get("snippet", "")
        if not isinstance(snippet_local, str):
            snippet_local = str(snippet_local)
        return snippet_local

    if not explicit_uuid and not is_likely_uuid:
        # Auto mode, non-UUID-looking input: treat as symbol.
        log_event(
            f"read_text_snippet: input {candidate!r} doesn't look like UUID; treating as symbol",
            "SNIPPET",
        )
        return await _snippet_by_symbol(candidate)

    # UUID path: delegate to beacon_get_code_snippet (includes hallucination tolerance).
    if _rate_limiter:
        await _rate_limiter.acquire()

    uuid_error: Exception | None = None
    result: Any = None
    try:
        result = await client.beacon_get_code_snippet(
            beacon_node_id=candidate,
            context=context,
        )
        if _rate_limiter:
            _rate_limiter.on_success()
    except Exception as e:  # noqa: BLE001
        if (
            _rate_limiter
            and hasattr(e, "__class__")
            and e.__class__.__name__ == "RateLimitError"
        ):
            _rate_limiter.on_rate_limit(getattr(e, "retry_after", None))
            # A rate-limit is a transient transport failure, NOT a
            # UUID-resolution miss; never mask it with the symbol fallback.
            raise
        # Any other exception means the UUID did not resolve to a snippet.
        uuid_error = e

    if uuid_error is None:
        if not isinstance(result, dict):
            raise RuntimeError("Unexpected result from beacon_get_code_snippet")
        if result.get("success", False):
            snippet = result.get("snippet", "")
            if not isinstance(snippet, str):
                snippet = str(snippet)
            return snippet
        # success=False is also a UUID-resolution failure -> fall back below.
        uuid_error = RuntimeError(
            result.get("error", "Unknown error from beacon_get_code_snippet")
        )

    # ------------------------------------------------------------------
    # UUID resolution failed -> SYMBOL FALLBACK.
    #
    # An agent that accidentally passes a symbol name to read_text_snippet_by_
    # uuid (a mistake that became more likely once the agent instructions were
    # trimmed for the Claude Code skill migration) should still get a snippet.
    # We reuse the ONE shared symbol-resolution pipeline via its structured,
    # NON-RAISING candidates mode (return_candidates_only=True) so we branch on
    # match_count DETERMINISTICALLY -- no fragile parsing of exception message
    # text. match_count is authoritative:
    #   1 -> read the snippet for that exact UUID (identical to what the symbol
    #        tool returns on a unique match, since both go through
    #        beacon_get_code_snippet).
    #   N -> raise the SAME structured disambiguation the symbol tool surfaces
    #        (candidate list with UUIDs), unchanged in all relevant aspects.
    #   0 -> raise a UUID-framed not-found error (the ONE far-end difference:
    #        the message matches the entry point the caller actually used).
    # ------------------------------------------------------------------
    log_event(
        f"read_text_snippet: UUID resolution failed for {candidate!r} "
        f"({uuid_error}); falling back to shared symbol resolver",
        "SNIPPET",
    )

    if _rate_limiter:
        await _rate_limiter.acquire()
    try:
        cand = await client.read_text_snippet_by_symbol(
            file_path=None,
            symbol=candidate,
            symbol_kind="auto",
            context=context,
            return_candidates_only=True,
        )
        if _rate_limiter:
            _rate_limiter.on_success()
    except Exception as e:  # noqa: BLE001
        if (
            _rate_limiter
            and hasattr(e, "__class__")
            and e.__class__.__name__ == "RateLimitError"
        ):
            _rate_limiter.on_rate_limit(getattr(e, "retry_after", None))
            raise
        # The candidates-only resolver does NOT raise on zero/many matches; an
        # exception here is a genuine internal failure. Surface it under the
        # UUID framing (that is the entry point the caller used).
        raise RuntimeError(
            f"Could not resolve {candidate!r} as a Workflowy UUID "
            f"(UUID lookup failed: {uuid_error}); the symbol-fallback resolver "
            f"itself errored: {e}"
        ) from e

    match_count = int(cand.get("match_count", 0)) if isinstance(cand, dict) else 0
    candidates = cand.get("candidates", []) if isinstance(cand, dict) else []

    if match_count == 1 and candidates:
        resolved_uuid = str(candidates[0].get("uuid") or "").strip()
        if resolved_uuid:
            log_event(
                f"read_text_snippet: symbol fallback resolved {candidate!r} -> "
                f"UUID {resolved_uuid}",
                "SNIPPET",
            )
            if _rate_limiter:
                await _rate_limiter.acquire()
            try:
                result2 = await client.beacon_get_code_snippet(
                    beacon_node_id=resolved_uuid,
                    context=context,
                )
                if _rate_limiter:
                    _rate_limiter.on_success()
            except Exception as e:  # noqa: BLE001
                if (
                    _rate_limiter
                    and hasattr(e, "__class__")
                    and e.__class__.__name__ == "RateLimitError"
                ):
                    _rate_limiter.on_rate_limit(getattr(e, "retry_after", None))
                raise
            if not isinstance(result2, dict) or not result2.get("success", False):
                raise RuntimeError(
                    f"Symbol fallback matched {candidate!r} to UUID {resolved_uuid}, "
                    f"but reading its snippet failed: "
                    f"{result2.get('error') if isinstance(result2, dict) else result2!r}"
                )
            snippet2 = result2.get("snippet", "")
            if not isinstance(snippet2, str):
                snippet2 = str(snippet2)
            return snippet2

    if match_count > 1:
        # AMBIGUOUS: surface the SAME disambiguation the symbol tool would,
        # including each candidate's UUID -- so the caller can retry with an
        # exact handle. Structured detection (match_count), not string-parsing.
        lines = [
            f"{candidate!r} did not resolve as a Workflowy UUID, and as a symbol "
            f"it is AMBIGUOUS ({match_count} matches). Retry with an exact UUID "
            f"(or a file_path via read_text_snippet_by_symbol):"
        ]
        for c in candidates:
            nm = c.get("name") or ""
            fp = c.get("file_path") or ""
            aq = c.get("ast_qualname") or ""
            uu = c.get("uuid") or ""
            detail = " | ".join(x for x in (nm, aq, fp) if x)
            lines.append(f"  - {uu}  {detail}".rstrip())
        raise RuntimeError("\n".join(lines))

    # ZERO matches by UUID AND by symbol: the one intentional far-end
    # difference -- a UUID-framed not-found error for the UUID entry point.
    raise RuntimeError(
        f"Could not resolve {candidate!r} as a Workflowy UUID "
        f"(UUID lookup failed: {uuid_error}) and no symbol matched it either. "
        f"Check the UUID, or pass a valid function/class/beacon symbol."
    )


# Tool: Beacon-based text snippet (read_text_file twin)
@mcp.tool(
    name="read_text_snippet",
    description=(
        "Return a raw text snippet anchored by a Cartographer beacon/AST/heading/file "
        "node, using the same resolution pipeline as beacon_get_code_snippet, but "
        "returning only the snippet text. This is the go-to replacement for "
        "read_text_file on Cartographer-mapped code: always use this (or its UUID/" "symbol "
        "variants) instead of read_text_file when working with mapped repos."
    ),
)
# @beacon[
#   id=auto-beacon@read_text_snippet-37kd,
#   role=⚡ read_text_snippet(beacon_node_id: str, context: int),
#   slice_labels=nexus-md-header-path,ra-snippet-range,f9-f12-handlers,ra-reconcile,ra-read-text-snippet,core-v1-keep,
#   kind=ast,
# ]
async def read_text_snippet(
    beacon_node_id: str,
    context: int = 20,
) -> str:
    """Return raw text snippet anchored by a Cartographer node.

    This is a thin wrapper around WorkFlowyClientNexus.beacon_get_code_snippet and
    read_text_snippet_by_symbol that returns only the ``snippet`` field as plain
    text. It uses the same resolution pipeline as beacon_get_code_snippet:

    - BEACON (AST|SPAN) metadata when present
    - AST_QUALNAME / MD_PATH when present for .py/.md
    - Implicit search or top-of-file fallback for other Cartographer FILE/child nodes

    Robustness:
    - If beacon_node_id doesn't look like a UUID (no hyphens, <8 chars, etc.),
      treats it as a symbol and routes through the client-level
      read_text_snippet_by_symbol helper.
    - Supports UUID hallucination tolerance (prefix matching) via
      beacon_get_code_snippet.

    This is the advanced, Cartographer-aware twin of read_text_file and should
    be used instead of read_text_file for any Cartographer-mapped code.
    """
    return await _read_text_snippet_impl(
        input_str=beacon_node_id,
        context=context,
        explicit_uuid=False,
    )


# Tool: UUID-based text snippet (explicit UUID variant)
@mcp.tool(
    name="read_text_snippet_by_uuid",
    description=(
        "Return a raw text snippet anchored by a Workflowy UUID. "
        "Explicit UUID variant of read_text_snippet. Use this for "
        "Cartographer-mapped code when you have a UUID from GLIMPSE; do not "
        "fall back to read_text_file. If the value does not resolve as a UUID, "
        "it is retried through the shared symbol resolver (so a symbol passed "
        "here by mistake still works); only if neither resolves is an error "
        "returned."
    ),
)
# @beacon[
#   id=auto-beacon@read_text_snippet_by_uuid-ji9w,
#   role=⚡ read_text_snippet_by_uuid(beacon_node_id: str, context: int),
#   slice_labels=nexus-md-header-path,ra-snippet-range,f9-f12-handlers,ra-reconcile,ra-read-text-snippet,core-v1-keep,
#   kind=ast,
# ]
async def read_text_snippet_by_uuid(
    beacon_node_id: str,
    context: int = 20,
) -> str:
    """Return raw text snippet anchored by a Cartographer node UUID.

    This is an explicit-UUID variant of read_text_snippet: input is treated as
    a UUID FIRST. Provided for naming symmetry:

    - read_text_snippet: accepts UUID or symbol (auto-detects)
    - read_text_snippet_by_uuid: explicit UUID intent
    - read_text_snippet_by_symbol: explicit symbol intent

    Supports UUID hallucination tolerance via prefix matching in the
    underlying beacon_get_code_snippet implementation.

    SYMBOL FALLBACK (added July 2026): if the value does NOT resolve as a UUID,
    it is retried through the SAME shared symbol-resolution pipeline that backs
    read_text_snippet_by_symbol / read_uuid_from_symbol (via its structured,
    non-raising candidates mode). So a symbol name accidentally passed to this
    UUID entry point still returns a snippet on a unique match, or a structured
    disambiguation list (with UUIDs) on an ambiguous one. Only when the value
    resolves as NEITHER a UUID NOR a symbol is an error raised -- and then it
    is framed as a UUID-not-found error, matching this entry point. This makes
    the by-uuid tool forgiving of the common UUID-vs-symbol mix-up without
    changing the unique-match result (identical to the symbol tool, since both
    ultimately read via beacon_get_code_snippet).
    """
    return await _read_text_snippet_impl(
        input_str=beacon_node_id,
        context=context,
        explicit_uuid=True,
    )


# Tool: Symbol-based text snippet (handle-first variant)
@mcp.tool(
    name="read_text_snippet_by_symbol",
    description=(
        "Return a raw text snippet by optional file path/name and symbol "
        "(function name, AST_QUALNAME, or beacon id/role). Avoids requiring "
        "agents to supply Workflowy UUIDs; the server resolves symbol → node → snippet."
    ),
)
# @beacon[
#   id=auto-beacon@read_text_snippet_by_symbol-ewti,
#   role=⚡ read_text_snippet_by_symbol(symbol: str, file_path, symbol_kind: str, context: int),
#   slice_labels=f9-f12-handlers,nexus-md-header-path,ra-snippet-range,ra-reconcile,ra-read-text-snippet,core-v1-keep,
#   kind=ast,
# ]
async def read_text_snippet_by_symbol(
    symbol: str,
    file_path: str | None = None,
    symbol_kind: str = "auto",
    context: int = 10,
) -> str:
    """Return raw text snippet resolved from symbol + optional file path.

    This is the go-to symbol-based snippet tool for Cartographer-mapped code;
    use this instead of read_text_file when you know a symbol and optional
    file path.

    This is a handle-based companion to read_text_snippet that resolves
    symbols (function names, AST_QUALNAME, beacon ids/roles) without
    requiring Workflowy UUIDs from agents. It:

    - Loads the cached /nodes-export snapshot.
    - Identifies Cartographer FILE nodes by their Path:/Root: headers.
    - Optionally restricts search to FILE(s) matching file_path (basename or full path).
    - Matches symbol within chosen FILE subtree(s) by:
        - Beacon id or role (BEACON blocks in note),
        - AST_QUALNAME (Python/JS/TS AST nodes),
        - Normalized node name (function/method/heading).
    - On unique match, delegates to beacon_get_code_snippet and returns snippet text.
    - On zero/multiple matches, raises NetworkError with disambiguation hints.

    Args:
        symbol: Function name, AST_QUALNAME, or beacon id/role to search for.
        file_path: Optional file path (basename or full path) to restrict search.
                   If None, searches all Cartographer FILE nodes.
        symbol_kind: "auto" (default), "beacon", "ast", or "name".
                     Controls which matching strategies are enabled.
        context: Lines of context around the snippet (default 10).

    Returns:
        Raw snippet text (same format as read_text_snippet).

    Raises:
        NetworkError when symbol is not found or is ambiguous.
    """
    client = get_client()

    async def _call(file_path_arg: str | None) -> dict:
        if _rate_limiter:
            await _rate_limiter.acquire()

        try:
            r = await client.read_text_snippet_by_symbol(
                file_path=file_path_arg,
                symbol=symbol,
                symbol_kind=symbol_kind,
                context=context,
            )
            if _rate_limiter:
                _rate_limiter.on_success()
        except Exception as e:  # noqa: BLE001
            if _rate_limiter and hasattr(e, "__class__") and e.__class__.__name__ == "RateLimitError":
                _rate_limiter.on_rate_limit(getattr(e, "retry_after", None))
            raise

        if not isinstance(r, dict):
            raise RuntimeError("Unexpected result from read_text_snippet_by_symbol")

        if not r.get("success", False):
            raise RuntimeError(r.get("error", "Unknown error from read_text_snippet_by_symbol"))

        return r

    try:
        result = await _call(file_path)
    except Exception as e_original:  # noqa: BLE001
        # Common failure mode: caller over-specifies file_path (wrong basename or
        # a partial/incorrect path). In those cases, resolving by symbol alone
        # often succeeds.
        fp = (file_path or "").strip()
        if fp:
            log_event(
                "read_text_snippet_by_symbol: first attempt failed with file_path="
                f"{file_path!r}; retrying without file_path. Error: {e_original}",
                "SNIPPET",
            )
            try:
                result = await _call(None)
            except Exception:  # noqa: BLE001
                # Prefer surfacing the original error (it contains the path that
                # was requested, which is useful for debugging).
                raise e_original
        else:
            raise

    snippet = result.get("snippet", "")
    if not isinstance(snippet, str):
        snippet = str(snippet)

    return snippet


# Tool: Symbol-to-UUID resolver (UUID-returning twin of read_text_snippet_by_symbol)
@mcp.tool(
    name="read_uuid_from_symbol",
    description=(
        "Resolve a symbol (function name, AST_QUALNAME, or beacon id/role) to its "
        "Workflowy UUID(s) WITHOUT reading source. Same parameters and resolution "
        "pipeline as read_text_snippet_by_symbol, but returns the resolved node "
        "UUID(s) instead of a code snippet. Use this to cheaply recover the UUID of "
        "a node you saw in a Markdown-mode GLIMPSE (which strips UUIDs) so you can "
        "tag/move/edit it, WITHOUT re-GLIMPSEing the whole slice in full/UUID mode. "
        "Returns match_count (0/1/N) and a structured candidates list; on a single "
        "match you get exactly one UUID, on many you get a disambiguation list (each "
        "with its UUID), and on none you get an empty list."
    ),
)
# @beacon[
#   id=auto-beacon@read_uuid_from_symbol-uuidsym,
#   role=⚡ read_uuid_from_symbol(symbol: str, file_path, symbol_kind: str),
#   slice_labels=f9-f12-handlers,nexus-md-header-path,ra-snippet-range,ra-reconcile,ra-read-text-snippet,core-v1-keep,
#   kind=ast,
# ]
async def read_uuid_from_symbol(
    symbol: str,
    file_path: str | None = None,
    symbol_kind: str = "auto",
) -> dict:
    """Resolve a symbol to its Workflowy UUID(s) without reading source.

    The UUID-returning twin of read_text_snippet_by_symbol. It runs the
    IDENTICAL symbol-resolution pipeline (FILE-node discovery, HIDE
    CARTOGRAPHER filtering, beacon/AST_QUALNAME/name matching, dotted-tail and
    contains fallbacks, and the very same per-candidate disambiguation detail),
    but at the final step returns the resolved node UUID(s) instead of the
    source bytes at that location.

    WHY: Markdown-mode GLIMPSE (the default) does not show UUIDs. Recovering a
    handful of UUIDs out of hundreds of visible nodes by re-GLIMPSEing the
    whole slice in full/UUID mode is hugely token-expensive (the bracketed form
    can be several times larger than the Markdown form). This tool resolves a
    single symbol straight to its UUID at near-zero cost -- ideal when you have
    read a beacon slice in Markdown and now want the UUIDs of the few nodes you
    intend to tag / move / edit.

    Args:
        symbol: Function name, AST_QUALNAME, or beacon id/role to resolve.
        file_path: Optional file path (basename or full path) to restrict the
                   search. If None, searches all Cartographer FILE nodes.
        symbol_kind: "auto" (default), "beacon", "ast", or "name".

    Returns:
        A dict with:
          - success (bool)
          - match_count (int): 0, 1, or N.
          - resolved_symbol / resolved_symbol_kind / resolved_symbol_kind_input
          - candidates (list): one descriptor per resolved node, each with
            uuid, name, file_path, ast_qualname, line, and via (which strategy
            matched). Length == match_count (capped; see truncated).
          - truncated (int): candidates omitted beyond the cap (N case only).

    Notes:
        - Unlike the snippet tool, zero and multiple matches do NOT raise -- the
          structured result reports match_count and the candidate list so the
          caller can decide. (A genuinely empty/invalid symbol still raises.)
        - Like the snippet tool, an over-specified file_path that fails is
          retried once without file_path (symbol alone often resolves).
    """
    client = get_client()

    async def _call(file_path_arg: str | None) -> dict:
        if _rate_limiter:
            await _rate_limiter.acquire()

        try:
            r = await client.read_uuid_from_symbol(
                file_path=file_path_arg,
                symbol=symbol,
                symbol_kind=symbol_kind,
            )
            if _rate_limiter:
                _rate_limiter.on_success()
        except Exception as e:  # noqa: BLE001
            if _rate_limiter and hasattr(e, "__class__") and e.__class__.__name__ == "RateLimitError":
                _rate_limiter.on_rate_limit(getattr(e, "retry_after", None))
            raise

        if not isinstance(r, dict):
            raise RuntimeError("Unexpected result from read_uuid_from_symbol")

        if not r.get("success", False):
            raise RuntimeError(r.get("error", "Unknown error from read_uuid_from_symbol"))

        return r

    try:
        result = await _call(file_path)
    except Exception as e_original:  # noqa: BLE001
        # Same retry posture as read_text_snippet_by_symbol: an over-specified
        # file_path (wrong basename / partial path) often resolves by symbol
        # alone. Note this only catches a genuine ERROR (e.g. no FILE node
        # matched the file_path); a successful resolution with match_count==0 is
        # NOT an error here and is returned directly.
        fp = (file_path or "").strip()
        if fp:
            log_event(
                "read_uuid_from_symbol: first attempt failed with file_path="
                f"{file_path!r}; retrying without file_path. Error: {e_original}",
                "SNIPPET",
            )
            try:
                result = await _call(None)
            except Exception:  # noqa: BLE001
                raise e_original
        else:
            raise

    return result


# Tool: AP-ID resolver (pure-Workflowy twin of read_uuid_from_symbol)
@mcp.tool(
    name="read_uuid_from_anchor_point",
    description=(
        "Resolve an anchor-point handle -- an AP-ID of the form [ap:CORE] (a "
        "variable-length base36 core, e.g. [ap:APRSLV3] or [ap:K7M2QF]) -- to its "
        "Workflowy UUID(s). This is the PURE-WORKFLOWY "
        "twin of read_uuid_from_symbol: AP-IDs are permanent, human-readable "
        "citation handles that live at the START of a plain Workflowy node's NAME "
        "and have NO on-disk backing, so read_uuid_from_symbol (which keys off "
        "Cartographer FILE/AST/beacon mappings) correctly returns 0 matches for "
        "them. Use this instead to turn an [ap:XXXXXX] you saw in a Markdown-mode "
        "GLIMPSE into a UUID you can act on. Input is lenient: pass '[ap:K7M2QF]', "
        "'ap:K7M2QF', or bare 'K7M2QF', in any case. Matching is a strict, exact "
        "match on the 6-char core, found only at the LEADING edge of a node name "
        "(after any leading whitespace/emoji) -- there is deliberately NO prefix or "
        "fuzzy fallback. Returns match_count (0/1/N) and a structured candidates "
        "list; a single match gives one UUID, duplicates (a copy/paste accident) "
        "return all colliding nodes as ambiguities (each with its UUID + node name) "
        "and are never auto-picked, and none gives an empty list."
    ),
)
# @beacon[
#   id=note-sessions@read_uuid_from_anchor_point-apid,
#   role=⚡ read_uuid_from_anchor_point(ap_id: str),
#   slice_labels=nexus--note-sessions,nexus-path-resolution-logic,ra-workflowy-cache,core-v1-keep,
#   kind=ast,
# ]
async def read_uuid_from_anchor_point(ap_id: str) -> dict:
    """Resolve an AP-ID handle ([ap:XXXXXX]) to its Workflowy UUID(s).

    The pure-Workflowy twin of read_uuid_from_symbol. AP-IDs (Mechanical
    Convention 1) are permanent, human-readable citation handles living at the
    start of a plain Workflowy node NAME with no on-disk backing, so the symbol
    resolver correctly returns zero matches for them; this tool resolves them.

    Args:
        ap_id: The AP-ID handle. Lenient input -- '[ap:K7M2QF]', 'ap:K7M2QF',
            or bare 'K7M2QF', in any case. Exact match on the 6-char core.

    Returns:
        A dict with:
          - success (bool)
          - match_count (int): 0, 1, or N.
          - resolved_ap_id (str | None): the normalized uppercase 6-char core,
            or None when ap_id was not a well-formed handle (match_count 0).
          - candidates (list): one {uuid, name} per matching node. Length ==
            match_count (capped).
          - truncated (int): candidates omitted beyond the cap (N case only).

    Notes:
        - Leading-only match (after leading whitespace/emoji): a note that
          merely REFERENCES an AP-ID mid-text is never matched.
        - Zero and multiple matches do NOT raise -- the structured result
          reports match_count and the candidate list so the caller decides.
          (A genuinely empty ap_id argument still raises.)
        - Delegates to the ONE shared resolver
          (resolve_uuid_from_anchor_point) that also backs the client method
          and the forthcoming anchor-point-family generalization.
    """
    client = get_client()

    if _rate_limiter:
        await _rate_limiter.acquire()

    try:
        result = await client.read_uuid_from_anchor_point(ap_id=ap_id)
        if _rate_limiter:
            _rate_limiter.on_success()
    except Exception as e:  # noqa: BLE001
        if _rate_limiter and hasattr(e, "__class__") and e.__class__.__name__ == "RateLimitError":
            _rate_limiter.on_rate_limit(getattr(e, "retry_after", None))
        return {"success": False, "error": str(e)}

    if not isinstance(result, dict):
        return {"success": False, "error": "Unexpected result from read_uuid_from_anchor_point"}

    return result


@mcp.tool(
    name="update_beacon_from_node",
    description=(
        "Update/create/delete a Cartographer beacon based on a single Workflowy "
        "node's name/note (F12-per-node). This only edits the underlying source "
        "file; the client should update the cached node name/note separately."
    ),
)
# @beacon[
#   id=auto-beacon@update_beacon_from_node-kiam,
#   role=⚡ update_beacon_from_node(node_id: str, name: str, note: str),
#   slice_labels=f9-f12-handlers,ra-reconcile,carto-rev-markdown-quick,core-v1-keep,nexus--tags,
#   kind=ast,
# ]
async def update_beacon_from_node(
    node_id: str,
    name: str,
    note: str,
) -> dict:
    """MCP wrapper for WorkFlowyClientNexus.update_beacon_from_node.

    The client is expected to:
    - Call this tool when F12 is pressed on a Cartographer-mapped node.
    - Use the returned "base_name" to update the cached node name (stripping
      trailing tags) via update_cached_node_name or equivalent.
    - Use the returned beacon metadata (role/slice_labels/comment) to
      rebuild the note's BEACON block for local cache sync.
    """
    client = get_client()

    if _rate_limiter:
        await _rate_limiter.acquire()

    try:
        result = await client.update_beacon_from_node(
            node_id=node_id,
            name=name,
            note=note,
        )
        if _rate_limiter:
            _rate_limiter.on_success()
        return result
    except Exception as e:  # noqa: BLE001
        if _rate_limiter and hasattr(e, "__class__") and e.__class__.__name__ == "RateLimitError":
            _rate_limiter.on_rate_limit(getattr(e, "retry_after", None))
        return {"success": False, "error": str(e)}


@mcp.tool(
    name="cartographer_refresh_async",
    description=(
        "Start an async Cartographer F12 refresh job (file or folder) via "
        "weave_worker.py and return a job_id for status polling."
    ),
)
# @beacon[
#   id=auto-beacon@cartographer_refresh_async-zk93,
#   role=⚡ cartographer_refresh_async(root_uuid: str, mode: str),
#   slice_labels=f9-f12-handlers,ra-reconcile,nexus-core-v1,ra-logging,ra-carto-jobs,core-v1-keep,
#   kind=ast,
# ]
async def cartographer_refresh_async(
    root_uuid: str,
    mode: str,
) -> dict:
    """Start a detached CARTO_REFRESH job for a FILE or FOLDER node.

    Args:
        root_uuid: Workflowy UUID of the Cartographer FILE or FOLDER node to refresh.
        mode: "file" for per-file refresh, "folder" for subtree refresh.
    """
    return await _start_carto_refresh_job(root_uuid=root_uuid, mode=mode)


# Resource: WorkFlowy Outline
@mcp.resource(
    uri="workflowy://outline",
    name="workflowy_outline",
    description="The complete WorkFlowy outline structure",
)
# @beacon[
#   id=auto-beacon@get_outline-zhch,
#   role=get_outline,
#   slice_labels=core-v1-keep,
#   kind=ast,
# ]
async def get_outline() -> str:
    """Get the complete WorkFlowy outline as a formatted string.

    Returns:
        Formatted string representation of the outline
    """
    client = get_client()

    if _rate_limiter:
        await _rate_limiter.acquire()

    try:
        # Get root nodes
        request = NodeListRequest(  # type: ignore[call-arg]
            limit=1000,  # Get many nodes
        )
        nodes, _ = await client.list_nodes(request)

        if _rate_limiter:
            _rate_limiter.on_success()

        # Format outline
        def format_node(node: WorkFlowyNode, indent: int = 0) -> str:
            lines = []
            prefix = "  " * indent + "- "
            status = "[x] " if node.cp else ""
            lines.append(f"{prefix}{status}{node.nm or '(untitled)'}")

            if node.no:
                note_prefix = "  " * (indent + 1)
                lines.append(f"{note_prefix}Note: {node.no}")

            if node.ch:
                for child in node.ch:
                    lines.append(format_node(child, indent + 1))

            return "\n".join(lines)

        outline_parts = [format_node(node) for node in nodes]
        return "\n".join(outline_parts)

    except Exception as e:
        if _rate_limiter and hasattr(e, "__class__") and e.__class__.__name__ == "RateLimitError":
            _rate_limiter.on_rate_limit(getattr(e, "retry_after", None))
        raise


# ===========================================================================
# SLICE-GROUP MCP TOOLS (Dan, 2026) - the agent-facing API for F8 slice groups,
# analogous to the anchor tools. A slice group is a named, id-keyed set of tag
# PREFIXES (+ optional root_uuid + description) that F8 / the future no-DOM
# projector expand. These tools let an agent LIST groups, GET one (by id or
# name), CREATE one, and UPDATE one (name / description / tags / root_uuid).
# The server is the SINGLE settings reader+writer: it reads live config from
# the tab (get_slice_group_config), does ALL normalization (tag base-collapse
# via normalize_slice_group_tags using the LIVE postfixes), then writes the
# whole canonical array back to the tab (set_slice_groups). Groups are keyed by
# a stable opaque id (minted with uuid4 here, matching the JS genGroupId
# contract); name is a convenience lookup that errors (returning the colliding
# ids) on duplicates.
# ===========================================================================


def _find_groups_by_name(groups: list[dict], name: str) -> list[dict]:
    """Return every group whose name matches ``name`` (case-insensitive, trimmed)."""
    want = (name or "").strip().lower()
    return [g for g in groups if str(g.get("name") or "").strip().lower() == want]


@mcp.tool(
    name="list_slice_groups",
    description=(
        "List all F8 SLICE GROUPS with full detail. A slice group is a named, "
        "id-keyed set of tag PREFIXES that F8 (and the forthcoming no-DOM "
        "server-side GLIMPSE-slice projector) expand. Returns, for every group: "
        "id (stable opaque UUID - the safe handle), name, description, tags "
        "(the group's slice-tag prefixes, '#'-less base form), root_uuid (the "
        "node that scopes the server-side slice projection; may be empty), and "
        "active (whether it is the currently-active F8 group). Also returns "
        "active_group_id and the live postfix config. Reads live config from "
        "the target Workflowy tab; fails loudly if no tab is reachable."
    ),
)
# @beacon[
#   id=slice-groups@tool_list_slice_groups,
#   slice_labels=f8-expand,nexus--config,ra-websocket,core-v1-keep,
#   kind=ast,
#   comment=MCP tool: read live slice-group config from the target tab and return every group's {id,name,description,tags,root_uuid,active} + active_group_id + postfixes. The list complement to get/create/update.
# ]
async def list_slice_groups(target_tab: str | None = None) -> dict:
    """Return every F8 slice group with full detail.

    Args:
        target_tab: Optional Workflowy tab alias/endpoint_id (omit for the
            single-tab case; slice-group config is tab-agnostic so the broker
            picks any connected tab).
    """
    try:
        groups, active_id, postfixes, _global_never, _reply = (
            await _resolve_slice_group_config(target_tab)
        )
        return {
            "success": True,
            "active_group_id": active_id,
            "postfixes": postfixes,
            "slice_groups": [_slice_group_public_view(g, active_id) for g in groups],
        }
    except Exception as e:  # noqa: BLE001
        return {"success": False, "error": str(e)}


@mcp.tool(
    name="get_slice_group",
    description=(
        "Get ONE F8 slice group by id (preferred, safest) OR by name. Returns "
        "the group's {id, name, description, tags, root_uuid, active}. Provide "
        "EITHER group_id OR name (group_id wins if both are given). If a NAME "
        "matches two or more groups, this fails and returns the colliding ids "
        "so you can retry with an exact group_id. Reads live config from the "
        "target Workflowy tab; fails loudly if no tab is reachable."
    ),
)
# @beacon[
#   id=slice-groups@tool_get_slice_group,
#   slice_labels=f8-expand,nexus--config,ra-websocket,core-v1-keep,
#   kind=ast,
#   comment=MCP tool: resolve one slice group by id (preferred) or name (errors with colliding ids on duplicate names) and return its public record.
# ]
async def get_slice_group(
    group_id: str | None = None,
    name: str | None = None,
    target_tab: str | None = None,
) -> dict:
    """Return one slice group resolved by id (preferred) or name."""
    try:
        if not group_id and not name:
            return {"success": False, "error": "Provide either group_id or name."}
        groups, active_id, _postfixes, _gn, _reply = (
            await _resolve_slice_group_config(target_tab)
        )
        target = None
        if group_id:
            # Prefix-tolerant id resolution (hallucinated-UUID backtracking,
            # shared with anchor/snippet/SCRY; key_prefix='grp-').
            idx, err = _resolve_slice_group_id(groups, group_id)
            if err:
                return err
            target = groups[idx]
        else:
            matches = _find_groups_by_name(groups, name or "")
            if not matches:
                return {"success": False, "error": f"No slice group named {name!r}."}
            if len(matches) > 1:
                return {
                    "success": False,
                    "error": (
                        f"{len(matches)} slice groups are named {name!r}; "
                        "retry with an exact group_id."
                    ),
                    "colliding_ids": [str(g.get("id")) for g in matches],
                }
            target = matches[0]
        return {"success": True, "slice_group": _slice_group_public_view(target, active_id)}
    except Exception as e:  # noqa: BLE001
        return {"success": False, "error": str(e)}


@mcp.tool(
    name="create_slice_group",
    description=(
        "Create a NEW F8 slice group. REQUIRED: name (non-empty), tags (the "
        "slice-tag prefixes - a comma-separated string OR a list; with or "
        "without a leading '#'), and root_uuid (the Workflowy node that scopes "
        "the server-side slice projection). OPTIONAL: description (free text; "
        "may be empty); make_active (default false - set true to make this the "
        "active F8 group). TAG NORMALIZATION (lenient, automatic): each tag is "
        "'#'-stripped, trimmed, de-duped; and if you pass a POSTFIX VARIANT "
        "(e.g. 'foo--expand', 'foo--suppress', 'foo--deprecated') it is "
        "COLLAPSED to its base ('foo') - a slice group stores only BASE "
        "prefixes (the postfixes are applied by the policy engine). Collapsed "
        "and dropped tokens are reported back. Returns the created group's full "
        "record including its new id. Reads+writes live config on the target "
        "tab; fails loudly if no tab is reachable."
    ),
)
# @beacon[
#   id=slice-groups@tool_create_slice_group,
#   slice_labels=f8-expand,nexus--config,ra-websocket,core-v1-keep,
#   kind=ast,
#   comment=MCP tool: mint a new slice group (uuid4 id), normalize tags to base prefixes via the LIVE postfixes, append to the array, optionally make active, persist via set_slice_groups, return the created record + collapsed/dropped report.
# ]
async def create_slice_group(
    name: str,
    tags,
    root_uuid: str,
    description: str = "",
    make_active: bool = False,
    target_tab: str | None = None,
) -> dict:
    """Create a new slice group (all of name / tags / root_uuid required)."""
    import uuid as _uuid

    try:
        if not (isinstance(name, str) and name.strip()):
            return {"success": False, "error": "name is required (non-empty)."}
        if not (isinstance(root_uuid, str) and root_uuid.strip()):
            return {"success": False, "error": "root_uuid is required (non-empty)."}
        groups, active_id, postfixes, _gn, _reply = (
            await _resolve_slice_group_config(target_tab)
        )
        norm = normalize_slice_group_tags(
            tags,
            auto_expand_postfix=postfixes["auto_expand"],
            suppress_postfix=postfixes["suppress"],
            deprecated_postfix=postfixes["deprecated"],
        )
        new_group = {
            "id": _uuid.uuid4().hex,
            "name": name.strip(),
            "prefixes": norm["bases"],
            "root_uuid": root_uuid.strip(),
            "description": (description or "").strip(),
        }
        next_groups = list(groups) + [new_group]
        next_active = new_group["id"] if make_active else active_id
        ws_conn, ws_queue = await get_ws_connection_with_grace_wait(max_wait_seconds=6.0)
        if not (ws_conn and ws_queue):
            return {"success": False, "error": "No live Workflowy tab to persist the slice group."}
        client = get_client()
        ack = await client.set_slice_groups(
            ws_connection=ws_conn,
            ws_queue=ws_queue,
            expand_groups=next_groups,
            active_group=next_active,
            target_tab=target_tab,
        )
        persisted = list(ack.get("expand_groups") or next_groups)
        persisted_active = ack.get("active_group") or next_active
        created = next(
            (g for g in persisted if str(g.get("id")) == new_group["id"]), new_group
        )
        return {
            "success": True,
            "slice_group": _slice_group_public_view(created, persisted_active),
            "tags_collapsed_from_variants": norm["collapsed"],
            "tags_dropped": norm["dropped"],
        }
    except Exception as e:  # noqa: BLE001
        return {"success": False, "error": str(e)}


@mcp.tool(
    name="update_slice_group",
    description=(
        "Update an existing F8 slice group, resolved by group_id (preferred) "
        "OR name (errors with colliding ids on a duplicate name). Pass ONLY "
        "the fields you want to change; any omitted field is left UNCHANGED. "
        "Updatable fields: name; description (free text, may be set to empty); "
        "tags (REPLACES the whole tag list - comma-separated string OR list, "
        "'#'-optional, normalized + postfix-variants collapsed to base exactly "
        "like create_slice_group); root_uuid. Also make_active (default false) "
        "to make this the active F8 group. Common use: the agent GLIMPSEs a "
        "slice and writes a better description. Returns the updated record "
        "(plus collapsed/dropped tag report when tags were changed). Reads+"
        "writes live config on the target tab; fails loudly if no tab."
    ),
)
# @beacon[
#   id=slice-groups@tool_update_slice_group,
#   slice_labels=f8-expand,nexus--config,ra-websocket,core-v1-keep,
#   kind=ast,
#   comment=MCP tool: resolve a group by id/name, apply ONLY the supplied fields (name/description/tags[replace, normalized]/root_uuid/make_active), persist the whole array via set_slice_groups, return the updated record. Omitted fields unchanged.
# ]
async def update_slice_group(
    group_id: str | None = None,
    name: str | None = None,
    new_name: str | None = None,
    description: str | None = None,
    tags=None,
    root_uuid: str | None = None,
    make_active: bool = False,
    target_tab: str | None = None,
) -> dict:
    """Update fields of one slice group (resolve by group_id or name).

    Note: ``name`` is the LOOKUP key (match an existing group by name);
    ``new_name`` RENAMES the group. To rename, resolve by group_id and pass
    new_name (or pass the old name as ``name`` and the new one as ``new_name``).
    """
    try:
        if not group_id and not name:
            return {"success": False, "error": "Provide either group_id or name to identify the group."}
        groups, active_id, postfixes, _gn, _reply = (
            await _resolve_slice_group_config(target_tab)
        )
        # Resolve target by id (preferred) or name.
        idx = -1
        if group_id:
            # Prefix-tolerant id resolution (hallucinated-UUID backtracking,
            # shared with anchor/snippet/SCRY; key_prefix='grp-').
            idx, err = _resolve_slice_group_id(groups, group_id)
            if err:
                return err
        else:
            matches = _find_groups_by_name(groups, name or "")
            if not matches:
                return {"success": False, "error": f"No slice group named {name!r}."}
            if len(matches) > 1:
                return {
                    "success": False,
                    "error": (
                        f"{len(matches)} slice groups are named {name!r}; "
                        "retry with an exact group_id."
                    ),
                    "colliding_ids": [str(g.get("id")) for g in matches],
                }
            idx = next((i for i, g in enumerate(groups) if g is matches[0]), -1)

        next_groups = [dict(g) for g in groups]  # shallow copies, safe to mutate
        target = next_groups[idx]
        collapsed: list = []
        dropped: list = []
        if isinstance(new_name, str) and new_name.strip():
            target["name"] = new_name.strip()
        if description is not None:
            target["description"] = str(description).strip()
        if root_uuid is not None:
            target["root_uuid"] = str(root_uuid).strip()
        if tags is not None:
            norm = normalize_slice_group_tags(
                tags,
                auto_expand_postfix=postfixes["auto_expand"],
                suppress_postfix=postfixes["suppress"],
                deprecated_postfix=postfixes["deprecated"],
            )
            target["prefixes"] = norm["bases"]
            collapsed = norm["collapsed"]
            dropped = norm["dropped"]

        next_active = str(target.get("id")) if make_active else active_id
        ws_conn, ws_queue = await get_ws_connection_with_grace_wait(max_wait_seconds=6.0)
        if not (ws_conn and ws_queue):
            return {"success": False, "error": "No live Workflowy tab to persist the slice group."}
        client = get_client()
        ack = await client.set_slice_groups(
            ws_connection=ws_conn,
            ws_queue=ws_queue,
            expand_groups=next_groups,
            active_group=next_active,
            target_tab=target_tab,
        )
        persisted = list(ack.get("expand_groups") or next_groups)
        persisted_active = ack.get("active_group") or next_active
        updated = next(
            (g for g in persisted if str(g.get("id")) == str(target.get("id"))), target
        )
        return {
            "success": True,
            "slice_group": _slice_group_public_view(updated, persisted_active),
            "tags_collapsed_from_variants": collapsed,
            "tags_dropped": dropped,
        }
    except Exception as e:  # noqa: BLE001
        return {"success": False, "error": str(e)}


# @beacon-close[
#   id=svcv1@shared-context-surface,
# ]
# @beacon-close[
#   id=svcv1@file-boundary,
# ]
if __name__ == "__main__":
    # ☢️ NUCLEAR LOGGING OPTION ☢️
    # Redirect EVERYTHING to sys.stderr so it appears in MCP console
    import sys
    import logging
    
    # 1. Setup Root Logger to DEBUG
    root = logging.getLogger()
    root.setLevel(logging.DEBUG)
    
    # 2. Clear existing handlers to prevent duplicate/swallowed logs
    for h in root.handlers[:]:
        root.removeHandler(h)
        
    # 3. Create NUCLEAR StreamHandler to stderr
    handler = logging.StreamHandler(sys.stderr)
    # Simple format: [TIME] [LEVEL] Message
    handler.setFormatter(logging.Formatter('[%(asctime)s] [%(levelname)s] %(name)s: %(message)s', datefmt='%H:%M:%S'))
    root.addHandler(handler)
    
    # 4. Monkey-patch sys.stdout to redirect to stderr (so print() works)
    # This captures generic print() statements from any library
    class StderrRedirector:
        def write(self, message):
            if message.strip(): # Avoid empty newline spam
                sys.stderr.write(f"[STDOUT] {message}\n")
        def flush(self):
            sys.stderr.flush()
            
    sys.stdout = StderrRedirector()

    # 5. Log startup confirmation (via DAGGER logger + root logger)
    log_event("☢️ NUCLEAR LOGGING ACTIVE: DEBUG LEVEL ☢️", "SERVER")
    local_logger = _ClientLogger("SERVER")
    local_logger.error("STDERR TEST: This should appear in console (via logger.error)")
    print("Standard Output Redirection Test", file=sys.stderr)

    # Run the server
    mcp.run(transport="stdio")
