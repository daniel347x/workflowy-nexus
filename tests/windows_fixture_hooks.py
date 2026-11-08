"""Deferred private upstream/job hooks and selected real broker/diagnostic tools."""
import asyncio
import os


def configure(server, lane):
    """Keep ordinary private providers; diagnostic tools call genuine installed owners."""
    async def idle_broker():
        await asyncio.Event().wait()

    if not os.environ.get('D2_BROKER_QUALIFICATION'):
        server.connect_to_broker = idle_broker

    async def export_fixture(self, **kwargs):
        await asyncio.sleep(0.05)
        return {"success": True}

    if os.environ.get("D2_NATIVE_WSL"):
        from pathlib import Path
        from windows_wsl_instrumentation import install
        snapshot = os.environ.get("D2_NATIVE_SNAPSHOT")
        install(server, lane, Path(snapshot) if snapshot else None)
    else:
        server.WorkFlowyClient.refresh_nodes_export_cache = export_fixture

    if os.environ.get("D2_OUTPUT_QUALIFICATION"):
        from windows_output_qualification import configure as configure_output
        configure_output(server, lane)
    if os.environ.get('D2_SEMANTIC_QUALIFICATION'):
        from windows_semantic_qualification import configure as configure_semantic
        configure_semantic(server, lane)
    if os.environ.get('D2_WHOLE_WORK_QUALIFICATION'):
        from windows_whole_work import configure as configure_whole
        configure_whole(server, lane)
    if os.environ.get('D2_BROKER_QUALIFICATION'):
        from windows_broker_qualification import configure as configure_broker
        configure_broker(server, lane)
    if os.environ.get('D2_DIAGNOSTIC_QUALIFICATION'):
        @server.mcp.tool(name='d2_diagnostic_qualify')
        async def diagnostic_tool() -> dict:
            """Run the private-data matrix through genuine installed reader owners."""
            from windows_semantic_qualification import diagnostic_matrix, reconcile_diagnostic_matrix
            return {'d1': await diagnostic_matrix(server, lane),
                    'u07': await reconcile_diagnostic_matrix(lane)}

    @server.mcp.tool(name="d2_native_job")
    async def fixture_job() -> dict:
        ctl = server.daemon_lifecycle.active_lifecycle()

        async def body():
            (lane / "job-started").write_text("started")
            while not (lane / "release-job").exists():
                if ctl.snapshot()["phase"] == "draining":
                    (lane / "drain-observed").write_text("draining")
                await asyncio.sleep(0.02)
            if os.environ.get('D2_SEMANTIC_QUALIFICATION'):
                from windows_semantic_qualification import accepted_work
                await accepted_work(server, lane, ctl)
            (lane / "job-completed").write_text("completed")

        task = ctl.spawn_admitted_child("D2-native-long-job", body())
        ctl.track_background_task(task, "D2-native-long-job")
        return {"job_id": "D2-native-fixture-job"}
