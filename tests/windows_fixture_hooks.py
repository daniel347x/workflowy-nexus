"""Deferred private upstream/job hooks and selected real broker/diagnostic tools."""
import asyncio
import os


# @beacon[
#   id=windows-fixture-hooks@configure,
#   slice_labels=nexus-loading-flow,mci-harness,
#   kind=ast,
#   comment=Keeps genuine handlers and accepted work with private upstream data; selected observer jobs and retained-GET reply-tail witnesses use inert admitted bodies without launching Cartographer changing shutdown ownership or manufacturing semantic completion.,
# ]
def configure(server, lane):
    """Keep real work; selected observer jobs and response tails are inert fixtures."""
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
    if os.environ.get("D2_IDLE_STREAMS_QUALIFICATION"):
        from windows_idle_streams import configure as configure_idle_streams
        configure_idle_streams(server, lane)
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

        @server.mcp.tool(name='d2_observer_job')
        async def observer_job(mode: str) -> dict:
            """An inert admitted body and real durable status, never a map refresh."""
            from workflowy_mcp.generic_jobs import generic_job_store, new_generic_job_id
            import time
            assert mode in ('held', 'completed')
            ctl = server.daemon_lifecycle.active_lifecycle()
            store = generic_job_store()
            job = {'job_id': new_generic_job_id('observer-fixture'), 'kind': 'OBSERVER_FIXTURE',
                   'status': 'running', 'result': None, 'created_at': time.time()}
            await store.write(job)

            async def body():
                if mode == 'held':
                    while not (lane / 'observer-release-jobs').exists():
                        await asyncio.sleep(.02)
                job.update(status='completed', result={'fixture_body': mode, 'effects': 0})
                await store.write(job)
                (lane / (job['job_id'] + '.json')).write_text(json.dumps({
                    'job': job, 'persisted': json.loads(store.path(job['job_id']).read_text(encoding='utf-8')),
                    'pid': os.getpid(), 'lifecycle': ctl.snapshot(), 'qpc': time.perf_counter()}))

            task = ctl.spawn_admitted_child(job['job_id'], body())
            ctl.track_background_task(task, job['job_id'])
            if mode == 'completed':
                await task
            return {'success': True, 'job_id': job['job_id'], 'status': job['status'],
                    'scope': 'Inert fixture body; real durable job status, not a Cartographer launch'}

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
