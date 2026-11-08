"""Deferred private upstream/job hooks and selected real broker/diagnostic tools."""
import asyncio
import os


# @beacon[
#   id=windows-fixture-hooks@configure,
#   slice_labels=nexus-loading-flow,mci-harness,
#   kind=ast,
#   comment=Keeps genuine handlers and accepted work with private upstream data; consumes the original-read hold once before drain and retains its native clock/lifecycle witness across later reads without manufacturing results or completion.,
# ]
def configure(server, lane):
    """Keep private data/holds at upstream; actual installed readers and work remain owners."""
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

    if os.environ.get('D2_OBSERVER_QUALIFICATION'):
        import httpx
        import json
        original_get = server.get_client

        def observer_client():
            """Supply one synthetic node at the real reader's private HTTP boundary."""
            client = original_get()
            if not getattr(client, '_fixture_observer_upstream', False):
                assert client._client is None, 'observer upstream must bind before first HTTP use'

                async def upstream(request):
                    descriptor = json.loads((lane / 'fixture-programs.json').read_text(encoding='utf-8'))
                    keys = [row['id'] for row in descriptor['programs'][:2]]
                    key = request.url.path.rsplit('/', 1)[-1]
                    assert request.method == 'GET' and key in keys, (
                         'unexpected private observer upstream request', request.method, request.url.path)
                    if len(keys) > 1 and key == keys[1] and (lane / 'observer-arm-original').exists():
                        (lane / 'observer-arm-original').unlink()
                        import time
                        ctl = server.daemon_lifecycle.active_lifecycle()
                        witness = {'pid': os.getpid(), 'node': key, 'entered_qpc': time.perf_counter(),
                                   'lifecycle_entered': ctl.snapshot()}
                        (lane / 'observer-original-entered.json').write_text(json.dumps(witness))
                        while not (lane / 'observer-release-original').exists():
                            await asyncio.sleep(.02)
                        witness['released_qpc'] = time.perf_counter()
                        witness['lifecycle_released'] = ctl.snapshot()
                        (lane / 'observer-original-released.json').write_text(json.dumps(witness))
                    node = next(row for row in client._nodes_export_cache['nodes'] if row['id'] == key)
                    with (lane / 'observer-upstream.jsonl').open('a', encoding='utf-8') as stream:
                        stream.write(json.dumps({'pid': os.getpid(), 'method': request.method,
                            'path': request.url.path, 'node': node}, ensure_ascii=False) + '\n')
                    return httpx.Response(200, json={'node': node})

                client._client = httpx.AsyncClient(base_url=client.base_url, transport=httpx.MockTransport(upstream))
                client._fixture_observer_upstream = True
            return client

        server.get_client = observer_client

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
