"""Incremental file prefixes on the existing writer; never a native drainer."""
from __future__ import annotations

import asyncio
import os
from pathlib import Path
import threading
from types import SimpleNamespace

import pytest

from workflowy_mcp import daemon_output as output, diagnostic_policy as policy, server, cache_index


@pytest.fixture
def owner(tmp_path, monkeypatch):
    monkeypatch.setattr(policy, "_output_state", None)
    monkeypatch.setattr(policy, "_counts", {})
    monkeypatch.setattr(policy, "_http_traffic", {})
    monkeypatch.setattr(policy, "_tool_traffic", {})
    path = tmp_path / "canonical.bin"
    fd = os.open(path, os.O_CREAT | os.O_APPEND | os.O_WRONLY | getattr(os, "O_BINARY", 0), 0o600)
    result = output.OutputOwner(fd, path=str(path), _start=False)
    yield result
    if result.file_thread is None:
        result._start_workers()
    result.finalize()
    os.close(fd)


def test_fixed_prefix_attribution_actual_bytes_lfs_and_incremental_reads_only_on_writer(owner, monkeypatch):
    reads = []
    original = os.read
    def observed(fd, count):
        value = original(fd, count)
        reads.append((threading.current_thread().name, len(value)))
        return value
    monkeypatch.setattr(os, "read", observed)
    initial = b"initial-native-\xff\n"
    first = "known-雪\nsecond\n".encode()
    chunk = b"unattributed-stream-chunk\n"
    os.write(owner._late_fd, initial)
    owner.submit(first, source_id="authored.source", template_id="first")
    owner.submit(chunk)
    owner._start_workers()
    owner.drain()
    snapshot = policy.output_snapshot()
    observed_prefix = snapshot["file_observation"]
    assert observed_prefix["status"] == "available" and observed_prefix["stale"] is False
    assert observed_prefix["bytes"] == len(initial + first + chunk)
    assert observed_prefix["observed_through"] == len(initial + first + chunk)
    assert observed_prefix["lf_count"] == 4
    assert observed_prefix["attributed_bytes"] == len(first) and observed_prefix["attributed_lfs"] == 2
    assert observed_prefix["unattributed_bytes"] == len(initial + chunk)
    assert observed_prefix["unattributed_lfs"] == 2
    assert observed_prefix["coverage_fraction"] == len(first) / len(initial + first + chunk)
    assert observed_prefix["file_identity"]["inode"] == os.fstat(owner._late_fd).st_ino
    managed = snapshot["managed_output"]
    assert managed["rendered_records"] == 1 and managed["stream_chunks"] == 1
    assert managed["rendered_bytes"] == managed["appended_bytes"] == len(first + chunk)
    assert managed["rendered_lfs"] == managed["appended_lfs"] == 3
    extra = b"native-after-prefix\n"
    os.write(owner._late_fd, extra)
    owner.submit(b"next\n", source_id="authored.source", template_id="second")
    owner.drain()
    after = policy.output_snapshot()
    assert after["file_observation"]["bytes"] == len(initial + first + chunk + extra + b"next\n")
    assert sum(count for _, count in reads) == after["file_observation"]["bytes"], "never rescan an old prefix"
    assert {name for name, _ in reads} == {"nexus-output-file"}
    snapshot["managed_output"]["sources"]["authored.source"]["first"]["appended_bytes"] = -1
    snapshot["file_observation"]["bytes"] = -1
    assert policy.output_snapshot()["managed_output"]["sources"]["authored.source"]["first"]["appended_bytes"] == len(first)
    assert policy.output_snapshot()["file_observation"]["bytes"] > 0
    owner.finalize()
    assert policy.output_snapshot()["file_observation"]["status"] == "retired"
    assert policy.output_snapshot()["file_observation"]["stale"] is True


def test_public_counter_read_copies_cached_state_without_io_fence_or_fresh_sample(owner, monkeypatch):
    owner._start_workers()
    owner.submit(b"prefix\n", source_id="fixture", template_id="prefix")
    owner.drain()
    old_prefix = policy.output_snapshot()["file_observation"]["observed_through"]
    entered, release = threading.Event(), threading.Event()
    write = owner._write
    def paused(fd, data):
        entered.set()
        release.wait()
        write(fd, data)
    owner._write = paused
    owner.submit(b"queued-after-prefix\n", source_id="fixture", template_id="queued")
    assert entered.wait(2)
    os.write(owner._late_fd, b"raw-progress-with-observer-paused\n")
    assert b"raw-progress" in Path(owner.path).read_bytes()
    calls = []
    def cache_snapshot():
        calls.append("one-cache-copy")
        return {"family": {"original": 17}}
    monkeypatch.setattr(cache_index, "counters_snapshot", cache_snapshot)
    monkeypatch.setattr(server.daemon_lifecycle, "active_lifecycle", lambda: SimpleNamespace(identity=SimpleNamespace(
        instance_id="fixture-instance", commit="f" * 40, package_version="fixture", identity_kind="fixture")))
    def forbidden(*args, **kwargs):
        raise AssertionError("public counters attempted file I/O or sampling/fence")
    try:
        with monkeypatch.context() as patch:
            patch.setattr(owner, "drain", forbidden)
            patch.setattr(owner, "_sample_output", forbidden, raising=False)
            patch.setattr(os, "open", forbidden)
            patch.setattr(os, "read", forbidden)
            patch.setattr(os, "stat", forbidden)
            patch.setattr(Path, "read_bytes", forbidden)
            patch.setattr(server, "get_client", forbidden)
            result = asyncio.run(server.build_system_registry().resolve("cache.counters").handler({}))
        assert calls == ["one-cache-copy"] and result["counters"] == {"family": {"original": 17}}
        assert result["output"]["instance_id"] == "fixture-instance"
        assert result["output"]["build"]["commit"] == "f" * 40
        assert result["output"]["file_observation"]["observed_through"] == old_prefix
        assert "separate process" in result["output"]["broker"]
    finally:
        release.set()
        owner.drain()


@pytest.mark.parametrize("failure", ["unreadable", "truncated", "append_failed"])
def test_unreconciled_or_failed_sampling_is_unknown_not_zero_and_fences_still_finish(owner, monkeypatch, failure):
    owner._start_workers()
    owner.submit(b"known-prefix\n", source_id="fixture", template_id="prefix")
    owner.drain()
    if failure == "unreadable":
        def denied(*args):
            raise OSError("fixture observation denied")
        monkeypatch.setattr(os, "read", denied)
        os.write(owner._late_fd, b"new-native\n")
    elif failure == "truncated":
        os.truncate(owner.path, 0)
    else:
        def failed(fd, data):
            os.write(fd, data[:2])  # A failed partial append is not claimed attributed.
            raise OSError("fixture disk full")
        owner._write = failed
        owner.submit(b"uncompleted\n", source_id="fixture", template_id="failed")
    owner.drain()
    snapshot = policy.output_snapshot()
    if failure == "append_failed":
        assert snapshot["file_observation"]["write_failures"] == 1
        assert snapshot["managed_output"]["failed_partial_bytes"] == "unknown"
        assert snapshot["managed_output"]["sources"]["fixture"]["failed"]["write_failures"] == 1
        assert snapshot["file_observation"]["unattributed_bytes"] == 2
    else:
        assert snapshot["file_observation"]["status"] == "unavailable"
        assert snapshot["file_observation"]["bytes"] is None
        assert snapshot["file_observation"]["coverage_fraction"] is None
        assert snapshot["file_observation"]["stale"] is True
        if failure == "truncated":
            # Regrowth cannot revive erased prefix/LF facts. Managed output
            # keeps working; only physical attribution remains unavailable.
            owner.submit(b"regrown-different-prefix\n" * 20)
            owner.drain()
            regrown = policy.output_snapshot()["file_observation"]
            assert regrown["status"] == "unavailable" and regrown["bytes"] is None
    owner.finalize()
    assert not owner.file_thread.is_alive()


def test_tool_counter_uses_final_outcome_once_not_the_discarded_attempt(monkeypatch):
    monkeypatch.setattr(policy, "_tool_traffic", {})
    result = {"success": False, "error": "real tool error at HTTP 200"}
    async def invoke():
        return result
    spec = SimpleNamespace(cache_backed=False, canonical_name="fixture.tool")
    assert asyncio.run(server._mcp_archive_operation_invoker(spec, {}, invoke)) is result
    async def raised():
        raise RuntimeError("raised tool")
    with pytest.raises(RuntimeError, match="raised tool"):
        asyncio.run(server._mcp_archive_operation_invoker(spec, {}, raised))
    assert policy.output_snapshot()["tool_traffic"] == {"fixture.tool": {
        "seen": 2, "success": 0, "error": 1, "raised": 1, "unknown": 0}}
