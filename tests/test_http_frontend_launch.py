"""Actual Start-script and nested-job witnesses on disposable installations."""
from __future__ import annotations

import asyncio
import json
import sys

import pytest

from test_http_frontend_preload import WindowsFixture, discovery_sequence

pytestmark = pytest.mark.skipif(sys.platform != "win32", reason="actual Windows launchers and kernel jobs")


@pytest.mark.parametrize("launcher", ["start-script", "outer-job"])
@pytest.mark.parametrize("peer", ["execution", "public"])
def test_real_launcher_and_outer_job_bind_both_peers(launcher, peer):
    import psutil
    from http_frontend_native_harness import system_handles, job_members

    fixture = WindowsFixture(None, installed=launcher == "start-script", start_script=launcher == "start-script",
                             nested=launcher == "outer-job")
    try:
        async def run():
            for mode in ("legacy", "2026-07-28"):
                elapsed, _ = await discovery_sequence(fixture, mode)
                assert elapsed < 2
            await fixture.wait_file("frontend.json")
        asyncio.run(run())
        facts = json.loads((fixture.root / "frontend.json").read_text(encoding="utf-8"))
        owner, public = facts["execution_pid"], facts["public_pid"]
        assert owner == fixture.process.pid
        assert psutil.Process(public).is_running()
        assert facts["outer_job"] is not None if launcher == "outer-job" else facts["outer_job"] is None
        if launcher == "start-script":
            assert facts["venv_executable"] == str(fixture.interpreter)
            assert "listener ready" in fixture.start_output
        rows = system_handles({owner, public})
        containing = next(row for row in rows if row["pid"] == owner and row["handle"] == facts["frontend_job"])
        child_jobs = [row for row in rows if row["pid"] == public and row["type"] == containing["type"]]
        assert len(child_jobs) == 1
        owner_jobs = [row for row in rows if row["pid"] == owner and row["type"] == containing["type"]]
        assert len(owner_jobs) == (2 if launcher == "outer-job" else 1)
        # This Windows build redacts kernel object addresses. Membership is
        # queried through the public API instead of assuming pointer visibility.
        # Every observer duplicate is closed before either peer is terminated.
        assert job_members(owner, facts["frontend_job"]) == [public]
        assert job_members(public, child_jobs[0]["handle"]) == [owner]
        for name in ("frontend_job", "metadata", "semaphore", "planned_exit", "listener_ready"):
            original = next(row for row in rows if row["pid"] == owner and row["handle"] == facts[name])
            assert not original["attributes"] & 2, (name, original)
        assert str(public) in facts["public_log"]
        assert "daemon output adoption failure" not in fixture.logs()
        victim = psutil.Process(owner if peer == "execution" else public)
        victim.kill()
        fixture.wait_exit()
        psutil.Process(public).wait(timeout=30) if psutil.pid_exists(public) else None
        assert not psutil.pid_exists(public)
    finally:
        fixture.cleanup()
