"""TEST ONLY: native socket/ASGI witnesses and saved-data upstream injection."""
from __future__ import annotations

import atexit
import asyncio
from collections import Counter
import ctypes
from ctypes import wintypes
import gc
import json
import os
from pathlib import Path
import time
import types
import weakref


def native_sample() -> dict:
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.GetCurrentProcess.restype = wintypes.HANDLE
    kernel.GetProcessHandleCount.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
    handles = wintypes.DWORD()
    if not kernel.GetProcessHandleCount(kernel.GetCurrentProcess(), ctypes.byref(handles)):
        raise ctypes.WinError(ctypes.get_last_error())

    class Memory(ctypes.Structure):
        _fields_ = [("cb", wintypes.DWORD), ("PageFaultCount", wintypes.DWORD)] + [
            (name, ctypes.c_size_t) for name in ("PeakWorkingSetSize", "WorkingSetSize",
                "QuotaPeakPagedPoolUsage", "QuotaPagedPoolUsage", "QuotaPeakNonPagedPoolUsage",
                "QuotaNonPagedPoolUsage", "PagefileUsage", "PeakPagefileUsage")]

    memory = Memory()
    memory.cb = ctypes.sizeof(memory)
    psapi = ctypes.WinDLL("psapi", use_last_error=True)
    psapi.GetProcessMemoryInfo.argtypes = [wintypes.HANDLE, ctypes.POINTER(Memory), wintypes.DWORD]
    if not psapi.GetProcessMemoryInfo(kernel.GetCurrentProcess(), ctypes.byref(memory), memory.cb):
        raise ctypes.WinError(ctypes.get_last_error())
    return {"handles": handles.value, "working_set_bytes": memory.WorkingSetSize,
            "peak_working_set_bytes": memory.PeakWorkingSetSize, "private_commit_bytes": memory.PagefileUsage,
             "gc_enabled": gc.isenabled(), "gc_count": gc.get_count(), "gc_stats": gc.get_stats(),
             "process_cpu_s": time.process_time()}


# @beacon[
#   id=windows-wsl-fixture@native-witnesses,
#   role=install: test-only native socket and saved-cache witnesses,
#   slice_labels=nexus-loading-flow,nexus--daemon,mci-harness,
#   kind=ast,
#   comment=Observes actual loop cleanup ASGI/QPC replies startup GC and full saved-data refresh; optional startup seeds or a real broker append race delegate unchanged lifespan GC while whole-work gates retain protected publication and delivery responsibility.,
# ]
def install(server, lane: Path, snapshot: Path | None):
    """Observe native traffic, real startup GC and optional whole-work inventories."""
    from workflowy_mcp import windows_accept

    counts = Counter()
    live = weakref.WeakSet()
    servers = weakref.WeakSet()
    started = time.time()
    refreshes = []
    startup_gc = []
    drain_posts = []
    tagged_replies = []
    long_stream_peers = set()
    held_long_transports = []
    from workflowy_mcp import broker_protocol
    original_gc = broker_protocol.gc_logs
    startup_probe = None
    if os.environ.get('D2_STARTUP_QUALIFICATION'):
        from windows_startup_qualification import StartupProbe, configure
        startup_probe = StartupProbe(server, lane, configure(lane))

    def measured_gc(*args, **kwargs):
        record = {'started_qpc': time.perf_counter(), 'started': time.time(),
                  'owner': original_gc.__module__ + '.' + original_gc.__qualname__}
        startup_gc.append(record)
        try:
            if startup_probe is not None:
                return startup_probe.run(original_gc, args, kwargs)
            if os.environ.get('D2_BROKER_QUALIFICATION'):
                from windows_broker_qualification import startup_race
                return startup_race(lane, original_gc, args, kwargs)
            return original_gc(*args, **kwargs)
        finally:
            record['completed_qpc'] = time.perf_counter()
            record['duration_s'] = record['completed_qpc'] - record['started_qpc']

    broker_protocol.gc_logs = measured_gc
    # The existing startup entry also exists at frozen fa1d372. Instrument
    # AFTER it, so a before proof measures stock cleanup rather than failing
    # merely because the new cleanup-installer symbol is absent.
    original_install = windows_accept.install_accept_retry

    class ClosingSocket:
        # Only during _call_connection_lost: preserve the actual OS calls and
        # exceptions, including a reset suppressed by the production repair.
        def __init__(self, sock, peer_kind, target):
            self.sock = sock
            self.peer_kind, self.target = peer_kind, target

        def shutdown(self, how):
            counts["shutdown_attempts"] += 1
            try:
                return self.sock.shutdown(how)
            except OSError as error:
                counts[f"shutdown_winerror_{getattr(error, 'winerror', None)}"] += 1
                counts[f"{self.peer_kind}_shutdown_winerror_{getattr(error, 'winerror', None)}"] += 1
                if self.target:
                    counts[f"long_sse_shutdown_winerror_{getattr(error, 'winerror', None)}"] += 1
                raise

        def close(self):
            counts["socket_close_attempts"] += 1
            if self.target:
                counts["long_sse_socket_close"] += 1
            return self.sock.close()

        def __getattr__(self, name):
            return getattr(self.sock, name)

    def instrument_loop(loop):
        result = original_install(loop)
        if not getattr(loop, "_d2_fixture_measured", False):
            factory = loop._make_socket_transport

            def make_socket(*args, **kwargs):
                transport = factory(*args, **kwargs)
                live.add(transport)
                counts["constructed"] += 1
                peer = transport.get_extra_info("peername")
                peer_kind = "loopback" if peer and peer[0] in ("127.0.0.1", "::1") else "wsl_nat"
                counts[peer_kind + "_constructed"] += 1
                owner = transport._server
                if owner is not None and owner not in servers:
                    servers.add(owner)
                    detach = owner._detach

                    def measured_detach(this, item, _detach=detach):
                        counts["actual_server_detach"] += 1
                        if item.get_extra_info("peername") in long_stream_peers:
                            counts["long_sse_actual_detach"] += 1
                        return _detach(item)

                    owner._detach = types.MethodType(measured_detach, owner)
                lost = transport._call_connection_lost

                def measured_lost(this, exc):
                    counts["cleanup_attempts"] += 1
                    if not this._called_connection_lost:
                        counts["first_cleanup"] += 1
                        if isinstance(exc, OSError):
                            counts[f"lost_winerror_{getattr(exc, 'winerror', None)}"] += 1
                        if this._sock is not None:
                            this._sock = ClosingSocket(this._sock, peer_kind, peer in long_stream_peers)
                    return lost(exc)

                transport._call_connection_lost = types.MethodType(measured_lost, transport)
                return transport

            loop._make_socket_transport = make_socket
            loop._d2_fixture_measured = True
        return result

    windows_accept.install_accept_retry = instrument_loop
    if os.environ.get("D2_OUTPUT_CENSUS"):
        original_callback = server.daemon_lifecycle.DaemonLifecycle.set_exit_callback

        def measured_callback(controller, callback):
            def observe_drained_exit():
                from windows_fixture_runtime import native_output_inventory
                native_output_inventory("late-drain", lifecycle=controller.snapshot(), traffic=dict(counts))
                callback()
            return original_callback(controller, observe_drained_exit)

        server.daemon_lifecycle.DaemonLifecycle.set_exit_callback = measured_callback
    original_app = server.mcp.http_app

    class MeasuredApp:
        def __init__(self, app):
            self.app = app

        def __getattr__(self, name):
            return getattr(self.app, name)

        async def __call__(self, scope, receive, send):
            if scope["type"] == "http":
                counts["http_" + scope["method"]] += 1
                peer = tuple(scope["client"]) if scope.get("client") else None
                peer_kind = "loopback" if peer and peer[0] in ("127.0.0.1", "::1") else "wsl_nat"
                counts[peer_kind + "_http_" + scope["method"]] += 1
                headers = dict(scope.get("headers", []))
                if headers.get(b"x-d2-long-stream") == b"1":
                    long_stream_peers.add(peer)
                    held_long_transports.extend(item for item in live if item.get_extra_info("peername") == peer)
                if scope["method"] == "POST" and scope["path"].endswith("/_nexus/drain"):
                    drain_posts.append({"wall": time.time(), "monotonic": time.monotonic()})
                tag = headers.get(b"x-d2-fresh-read")
                semantic_hold = headers.get(b'x-d2-semantic-hold') == b'1'

                async def measured_send(message):
                    await send(message)
                    if tag and scope["method"] == "POST" and message["type"] == "http.response.body" and not message.get("more_body"):
                        tagged_replies.append({"tag": tag.decode(), "wall": time.time(), "monotonic": time.monotonic()})
                    if semantic_hold and message['type'] == 'http.response.body' and not message.get('more_body'):
                        from windows_semantic_qualification import event
                        event(lane, 'held-response', lifecycle=server.daemon_lifecycle.active_lifecycle().snapshot())

                return await self.app(scope, receive, measured_send)
            return await self.app(scope, receive, send)

    def measured_app(*args, **kwargs):
        return MeasuredApp(original_app(*args, **kwargs))

    server.mcp.http_app = measured_app
    if snapshot:
        from workflowy_mcp.client import api_client_etch
        original_refresh = server.WorkFlowyClient.refresh_nodes_export_cache

        async def saved_fetch(client, **kwargs):
            from windows_fixture_cache import fixture_payload
            if os.environ.get('D2_WHOLE_WORK_QUALIFICATION'):
                from windows_whole_work import saved_fetch_gate
                await saved_fetch_gate(server, lane)
            return await asyncio.to_thread(fixture_payload, snapshot)

        api_client_etch.fetch_nodes_export_uncached = saved_fetch

        async def measured_refresh(client, *args, **kwargs):
            event = {"started": time.time(), 'started_qpc': time.perf_counter()}
            refreshes.append(event)
            try:
                result = await original_refresh(client, *args, **kwargs)
                event["node_count"] = result.get("node_count")
                event["status"] = result.get("status")
                return result
            finally:
                event["completed"] = time.time()
                event['completed_qpc'] = time.perf_counter()
                event['duration_s'] = event['completed_qpc'] - event['started_qpc']

        server.WorkFlowyClient.refresh_nodes_export_cache = measured_refresh

    def metrics():
        client = server.get_client()
        cache = client._nodes_export_cache
        rows = list(live)
        return {"pid": os.getpid(), "sampled": time.time(), "instrumentation_installed": started,
                "counts": dict(counts), "live_transport_objects": len(rows),
                "held_long_transport_objects": len(held_long_transports),
                "pending_dead_transports": sum(item.is_closing() and not item._called_connection_lost for item in rows),
                "attached_transport_count": sum(len(owner._clients) for owner in servers),
                "cache_node_count": len(cache.get("nodes", [])) if cache else 0,
                "refreshes": refreshes, 'startup_gc': startup_gc,
                "drain_posts": drain_posts, "tagged_post_replies": tagged_replies,
                **native_sample()}

    @server.mcp.tool(name="d2_native_metrics")
    async def fixture_metrics() -> dict:
        result = metrics()
        if os.environ.get("D2_OUTPUT_CENSUS"):
            from windows_fixture_runtime import native_output_inventory
            controller = server.daemon_lifecycle.active_lifecycle()
            result["output_census"] = native_output_inventory(
                "running", lifecycle=controller.snapshot(), traffic=result["counts"])
        path = lane / f"native-metrics-{os.getpid()}.json"
        path.write_text(json.dumps(result, indent=2))
        return result

    def final_witness():
        # No server/cache dependency during interpreter finalization.
        (lane / f"native-final-{os.getpid()}.json").write_text(json.dumps({
            "pid": os.getpid(), "sampled": time.time(), "counts": dict(counts), "refreshes": refreshes,
            'startup_gc': startup_gc,
            "drain_posts": drain_posts, "tagged_post_replies": tagged_replies}))

    atexit.register(final_witness)
