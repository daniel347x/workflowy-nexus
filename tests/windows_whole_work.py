"""TEST ONLY: real keyed ETCH and Cartographer work with private HTTP effects.

Only the upstream HTTP peer and observation/release points are injected. Family
dispatch, effects classification, receipt stores, ETCH recursion, governor,
Cartographer admission/body/finalizer/delivery and cache publication are genuine.
The existing native fixture remains the only process/restart/custody authority.
"""
from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path
import time
import uuid
from collections.abc import Mapping


def corpus(lane):
    ids = {name: str(uuid.uuid5(uuid.NAMESPACE_URL, 'daemon-fixes/c081/' + name))
           for name in ('sync', 'async', 'folder', 'file')}
    rows = [dict(id=ids[name], name='C081 ' + name, note='', parent_id=None, priority=index)
            for index, name in enumerate(('sync', 'async', 'folder'))]
    rows[-1]['note'] = f'Root: {lane}'
    rows.append(dict(id=ids['file'], name='🐍 whole-source.py',
                     note='Path: whole-source.py', parent_id=ids['folder'], priority=0))
    if os.environ.get('D2_SEMANTIC_JOB_QUALIFICATION'):
        for index, case in enumerate(('lost', 'adopt', 'failed'), 1):
            ids[case] = str(uuid.uuid5(uuid.NAMESPACE_URL, 'daemon-fixes/c143/' + case))
            rows.append(dict(id=ids[case], name='🐍 semantic-' + case + '.py',
                note='Path: semantic-' + case + '.py', parent_id=ids['folder'], priority=index))
    return rows, ids


def write(path, value):
    temporary = path.with_suffix(path.suffix + '.tmp')
    temporary.write_text(json.dumps(value, ensure_ascii=False, indent=2, default=json_default), encoding='utf-8')
    temporary.replace(path)


def json_default(value):
    if isinstance(value, Mapping):
        return dict(value)
    if isinstance(value, (Path, BaseException)):
        return str(value)
    raise TypeError(type(value).__name__)


def event(lane, name, **facts):
    from workflowy_mcp.daemon_identity import installed_identity
    identity = installed_identity()
    row = dict(event=name, pid=os.getpid(), commit=identity.commit,
               instance_id=identity.instance_id, qpc=time.perf_counter(), wall_time_ns=time.time_ns(), **facts)
    write(lane / f'whole-{name}-{os.getpid()}.json', row)
    return row


async def gate(lane, name):
    while not (lane / ('whole-release-' + name)).exists():
        await asyncio.sleep(.02)


def upstream_nodes(lane):
    path = lane / 'whole-upstream.json'
    return json.loads(path.read_text(encoding='utf-8')) if path.exists() else {}


# @beacon[
#   id=windows-whole-work@configure,
#   slice_labels=nexus-loading-flow,nexus--mcp-api,ra-carto-jobs,mci-harness,
#   kind=ast,
#   comment=Injects private HTTP effects and delegates genuine ETCH or semantic FILE work; semantic holds target only named CREATE bodies and never the earlier FILE header write. Retained launch answers real failures terminal artifacts and full-size delivery keep their original owners.,
# ]
def configure(server, lane):
    import httpx
    from workflowy_mcp import generic_jobs, invocations
    from workflowy_mcp.mutation_locks import held_mutation_lock_regions

    rows, ids = corpus(lane)
    original_get = server.get_client
    effects_path = lane / 'whole-effects.jsonl'
    semantic_jobs = bool(os.environ.get('D2_SEMANTIC_JOB_QUALIFICATION'))
    if semantic_jobs:
        from workflowy_mcp.diagnostic_policy import output_snapshot
        event(lane, 'semantic-policy-before', policy=output_snapshot())
        async def slice_config(target_tab=None):
            # Inert extension vocabulary only. Real suppression, symbol indexes
            # and the published live cache still decide every resolution.
            return [], None, {}, ['wfy-suppress'], {}
        server._resolve_slice_group_config = slice_config

    async def transport(request):
        # This is an upstream fake account, not a body/runner/cache replacement.
        nodes = {row['id']: row for row in rows}
        nodes.update(upstream_nodes(lane))
        parts = request.url.path.rstrip('/').split('/')
        terminal = parts[-1]
        body = json.loads(request.content) if request.content else {}
        if request.method == 'GET':
            if terminal == 'nodes':
                parent = request.url.params.get('parent_id', request.url.params.get('parentId'))
                return httpx.Response(200, json={'nodes': [row for row in nodes.values() if row.get('parent_id') == parent]})
            return httpx.Response(200, json={'node': nodes[terminal]})
        stored = upstream_nodes(lane)
        if request.method == 'POST' and terminal == 'nodes':
            parent = body.get('parent_id', body.get('parentId'))
            assert parent in nodes, 'private upstream parent is absent'
            if semantic_jobs and parent == ids['failed'] and any(
                    node.get('parent_id') == parent for node in stored.values()):
                failure = event(lane, 'semantic-upstream-failure', body=body,
                      held=[dict(kind=r.kind, key=r.key) for r in held_mutation_lock_regions()],
                      lifecycle=server.daemon_lifecycle.active_lifecycle().snapshot())
                with (lane / 'semantic-upstream-failures.jsonl').open('a', encoding='utf-8') as stream:
                    stream.write(json.dumps(failure, ensure_ascii=False) + '\n')
                raise RuntimeError('C143 original private upstream create failure after one committed effect')
            key = str(uuid.uuid4())
            stored[key] = dict(id=key, name=body['name'], note=body.get('note', ''), parent_id=parent,
                               priority=len([n for n in nodes.values() if n.get('parent_id') == parent]),
                               createdAt=1700000000, modifiedAt=1700000000)
            result = {'item_id': key}
            label = ('sync' if parent == ids['sync'] else 'async' if parent == ids['async'] else
                      'carto' if parent == ids['file'] else 'child')
            if semantic_jobs:
                label = next((case for case in ('lost', 'adopt', 'failed') if parent == ids[case]), label)
        elif request.method == 'DELETE':
            assert terminal in stored, 'private upstream cannot delete original input'
            stored.pop(terminal)
            result, label = {'status': 'ok'}, 'carto'
        elif request.method == 'POST':
            key = parts[-2] if terminal in ('move', 'complete', 'uncomplete') else terminal
            assert key in stored or key in ids.values(), 'private upstream cannot change original input'
            stored.setdefault(key, dict(nodes[key]))
            if terminal == 'move':
                stored[key]['parent_id'] = body.get('parent_id', body.get('parentId'))
            else:
                stored[key].update(body)
            result, label = {'status': 'ok'}, 'carto'
        else:
            raise AssertionError(f'unexpected private HTTP route: {request.method} {request.url.path}')
        held = [dict(kind=r.kind, key=r.key) for r in held_mutation_lock_regions()]
        assert held, 'real mutation reached the upstream without its graph grant'
        write(lane / 'whole-upstream.json', stored)
        fact = event(lane, 'effect-' + str(len(effects_path.read_text(encoding='utf-8').splitlines()) if effects_path.exists() else 0),
                     label=label, method=request.method, path=request.url.path, body=body, result=result,
                     held=held, lifecycle=server.daemon_lifecycle.active_lifecycle().snapshot())
        with effects_path.open('a', encoding='utf-8') as stream:
            stream.write(json.dumps(fact, ensure_ascii=False) + '\n')
        held_labels = ('lost', 'adopt', 'failed') if semantic_jobs else ('sync', 'async', 'carto')
        if label in held_labels and not (lane / f'whole-{label}-entered').exists():
            (lane / f'whole-{label}-entered').write_text('actual HTTP effect committed; response held')
            await gate(lane, 'body-' + label if semantic_jobs else 'body')
        return httpx.Response(200, json=result)

    def get_client():
        client = original_get()
        if not getattr(client, '_c081_private_http', False):
            assert client._client is None, 'private upstream must bind before first HTTP use'
            client._client = httpx.AsyncClient(base_url=client.base_url, transport=httpx.MockTransport(transport))
            client._c081_private_http = True
        return client
    server.get_client = get_client

    original_retain = invocations.InvocationStore.retain
    async def retain(store, invocation, result):
        if invocation.family == 'node' and invocation.verb == 'etch':
            fingerprint = json.loads(invocation.fingerprint)
            if fingerprint['arguments']['params'].get('execution', 'sync') == 'sync':
                event(lane, 'receipt-entered', invocation_id=invocation.invocation_id,
                      lifecycle=server.daemon_lifecycle.active_lifecycle().snapshot())
                await gate(lane, 'persistence')
        await original_retain(store, invocation, result)
        event(lane, 'receipt-' + invocation.invocation_id, path=str(store.path(invocation.invocation_id)),
              record=json.loads(store.path(invocation.invocation_id).read_text(encoding='utf-8')))
    invocations.InvocationStore.retain = retain

    original_write = generic_jobs.GenericJobStore.write
    async def persist(store, job):
        if job['status'] in ('completed', 'failed', 'cancelled'):
            event(lane, 'generic-terminal-entered', job_id=job['job_id'], result=job['result'],
                  lifecycle=server.daemon_lifecycle.active_lifecycle().snapshot())
            await gate(lane, 'persistence')
        await original_write(store, job)
        event(lane, 'generic-' + job['status'], record=json.loads(store.path(job['job_id']).read_text(encoding='utf-8')))
    generic_jobs.GenericJobStore.write = persist

    original_finalize = server._finalize_carto_task
    async def finalize(spec, control, outcome):
        if semantic_jobs:
            case = next(case for case in ('lost', 'adopt', 'failed') if spec.root_uuid == ids[case])
            event(lane, case + '-finalizer-entered', job_id=spec.job_id, outcome=dict(outcome),
                  lifecycle=server.daemon_lifecycle.active_lifecycle().snapshot())
            await gate(lane, 'persistence-' + case)
            await original_finalize(spec, control, outcome)
            files = {}
            for path in [spec.job_file, *spec.job_file.with_suffix('').rglob('*')]:
                if path.is_file():
                    data = path.read_bytes()
                    files[str(path)] = {'bytes': len(data), 'sha256': __import__('hashlib').sha256(data).hexdigest(),
                                        'hex': data.hex()}
            event(lane, case + '-finalizer-completed', job_id=spec.job_id,
                  terminal=dict(control.terminal_result), artifacts=files,
                  obligation=server._carto_final_obligations[spec.job_id].snapshot(),
                  policy=output_snapshot(),
                  lifecycle=server.daemon_lifecycle.active_lifecycle().snapshot())
            return
        event(lane, 'carto-finalizer-entered', job_id=spec.job_id, outcome=dict(outcome),
              lifecycle=server.daemon_lifecycle.active_lifecycle().snapshot())
        await gate(lane, 'persistence')
        await original_finalize(spec, control, outcome)
        event(lane, 'carto-finalizer-completed', job_id=spec.job_id,
              terminal=dict(control.terminal_result), obligation=server._carto_final_obligations[spec.job_id].snapshot())
    server._finalize_carto_task = finalize

    original_finish = server._finish_carto_final_batch
    async def finish(*args, **kwargs):
        value = await original_finish(*args, **kwargs)
        records = [record.snapshot() for record in server._carto_final_obligations.values()]
        name = 'carto-publication'
        if semantic_jobs:
            name += '-' + str(time.time_ns())
        event(lane, name, records=records)
        return value
    server._finish_carto_final_batch = finish


async def saved_fetch_gate(server, lane):
    """One failing upstream fetch, then a held actual full publication attempt."""
    if not server._carto_final_live_attempts:
        return
    if os.environ.get('D2_SEMANTIC_JOB_QUALIFICATION') and not (
            lane / f'whole-failed-finalizer-completed-{os.getpid()}.json').exists():
        return
    if not (lane / f'whole-fetch-failed-{os.getpid()}.json').exists():
        event(lane, 'fetch-failed', tasks=list(server._carto_inprocess_tasks),
              drain_snapshot=server._daemon_drain_snapshot())
        raise RuntimeError('C081 private upstream first final fetch failure')
    event(lane, 'fetch-held', tasks=list(server._carto_inprocess_tasks),
          drain_snapshot=server._daemon_drain_snapshot(),
          obligations=[record.snapshot() for record in server._carto_final_obligations.values()])
    await gate(lane, 'refresh')


def arguments(params, key, intent='invoke'):
    return {'verb': 'etch', 'params': {**params, '_nexus': {'protocol': 1, 'invocation_id': key, 'intent': intent}}}


async def recover(client, family, args):
    from windows_wsl_clients import rpc_value
    return await client._send_tool(family, args)


# @beacon[
#   id=windows-whole-work@begin,
#   slice_labels=nexus-loading-flow,nexus--mcp-api,mci-harness,
#   kind=ast,
#   comment=Starts the selected genuine public work on private native HTTP: original recursive ETCH and FILE lost sockets or semantic-map same-key recovery adoption and discovery; real adapters retain each original key without launching another job.,
# ]
async def begin(companion, url, lane):
    if os.environ.get('D2_SEMANTIC_JOB_QUALIFICATION'):
        return await begin_semantic_jobs(lane)
    from oc_common import WorkflowyHTTP
    from windows_wsl_clients import await_file
    _, ids = corpus(lane)
    state = {'keys': {name: 'nxi1-' + str(uuid.uuid4()) for name in ('sync', 'async', 'carto', 'unknown', 'refused')}}
    state['params'] = {name: {'parent_handle': ids[name], 'nodes': [
        {'name': 'C081 ' + name + ' root', 'children': [{'name': 'C081 ' + name + ' child'}]}],
        'execution': 'async' if name == 'async' else 'sync'} for name in ('sync', 'async')}
    state['carto_params'] = {'node_handle': ids['file'], 'mode': 'file'}
    from urllib.parse import urlsplit
    import socket
    import struct
    parsed = urlsplit(url)
    async with WorkflowyHTTP() as client:
        for index, name in enumerate(('sync', 'async', 'carto')):
            args = arguments(state['params'][name], state['keys'][name]) if name != 'carto' else {
                'verb': 'map.refresh', 'params': {**state['carto_params'], '_nexus': {
                    'protocol': 1, 'invocation_id': state['keys'][name], 'intent': 'invoke'}}}
            wire = json.dumps({'jsonrpc': '2.0', 'id': index + 100, 'method': 'tools/call',
                               'params': {'name': 'beacon' if name == 'carto' else 'node', 'arguments': args}}).encode()
            sock = socket.create_connection((parsed.hostname, parsed.port), timeout=10)
            headers = {**client._headers, 'Host': f'{parsed.hostname}:{parsed.port}', 'Content-Length': str(len(wire))}
            sock.sendall((f'POST {parsed.path} HTTP/1.1\r\n' + ''.join(f'{k}: {v}\r\n' for k, v in headers.items()) + '\r\n').encode() + wire)
            try:
                await await_file(lane / f'whole-{name}-entered', 120)
            finally:
                sock.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, struct.pack('ii', 1, 0))
                sock.close()
            state.setdefault('lost_observers', []).append({'row': name, 'reply_read': False, 'SO_LINGER_reset': True})
    write(lane / 'whole-call-state.json', state)
    return state


# @beacon[
#   id=windows-whole-work@finish,
#   slice_labels=nexus-loading-flow,nexus--mcp-api,ra-carto-jobs,mci-harness,
#   kind=ast,
#   comment=Releases selected actual work during drain while retaining separate terminal persistence finalizer and retried-publication holds; semantic status consumers remain alive through natural exit instead of blocking it and exact-successor readback keeps original job identities.,
# ]
async def finish(companion, lane, state, old):
    if state.get('semantic_jobs'):
        return await finish_semantic_jobs(lane, state, old)
    from oc_common import WorkflowyHTTP
    from windows_wsl_clients import await_file, rpc_value
    async with WorkflowyHTTP() as client:
        joined = asyncio.create_task(recover(client, 'node', arguments(state['params']['sync'], state['keys']['sync'], 'recover')))
        try:
            # Use another real framing stream while the first is joining.
            async with WorkflowyHTTP() as other:
                conflict = await other._send_tool('node', arguments({**state['params']['sync'], 'nodes': [{'name': 'conflict must not land'}]}, state['keys']['sync']))
                unknown = await other._send_tool('node', arguments(state['params']['sync'], state['keys']['unknown'], 'recover'))
                refused = await other._send_tool('node', arguments(state['params']['sync'], state['keys']['refused']))
                launch = await other._send_tool('node', arguments(state['params']['async'], state['keys']['async'], 'recover'))
                state.update(conflict=conflict, unknown=unknown, refused=refused, async_launch=launch,
                             joined_pending_before_release=not joined.done())
                write(lane / 'whole-draining.json', state)
                (lane / 'whole-release-body').write_text('new admission refused; release actual accepted upstream replies')
                for name in ('receipt-entered', 'generic-terminal-entered', 'carto-finalizer-entered'):
                    await await_file(lane / f'whole-{name}-{old["pid"]}.json', 120)
                state['persistence_hold_events'] = [json.loads((lane / f'whole-{name}-{old["pid"]}.json').read_text(encoding='utf-8'))
                    for name in ('receipt-entered', 'generic-terminal-entered', 'carto-finalizer-entered')]
                (lane / 'whole-release-persistence').write_text('actual terminal persistence and finalizer release')
                await await_file(lane / f'whole-fetch-held-{old["pid"]}.json', 120)
                # The actual task pointers are already clear; delivery responsibility remains.
                state['refresh_hold'] = json.loads((lane / f'whole-fetch-held-{old["pid"]}.json').read_text(encoding='utf-8'))
                (lane / 'whole-release-refresh').write_text('actual final refresh fetch and publication release')
            state['sync_answer'] = await joined
        except BaseException:
            # Release fixture gates BEFORE WorkflowyHTTP joins its still-owned
            # framing transaction on context exit. No cancellation of real work.
            for name in ('body', 'persistence', 'refresh'):
                (lane / ('whole-release-' + name)).write_text('failed whole-work observer: ordinary work release')
            await asyncio.gather(joined, return_exceptions=True)
            raise
    write(lane / 'whole-completed.json', state)
    return state


async def successor(companion, lane, stage, state):
    if state.get('semantic_jobs'):
        return await semantic_job_successor(lane, stage, state)
    from oc_common import WorkflowyHTTP
    from windows_wsl_clients import rpc_value
    async with WorkflowyHTTP() as client:
        answers = {name: await client._send_tool('node', arguments(state['params'][name], state['keys'][name], 'recover'))
                   for name in ('sync', 'async')}
        carto = await client._send_tool('beacon', {'verb': 'map.refresh', 'params': {
            **state['carto_params'], '_nexus': {'protocol': 1, 'invocation_id': state['keys']['carto'], 'intent': 'recover'}}})
        jobs = {}
        for name, answer in (('async', answers['async']), ('carto', carto)):
            job_id = rpc_value(answer)['job']['id']
            jobs[name] = rpc_value(await client._send_tool('system', {'verb': 'job.status', 'params': {'job_id': job_id}}))
    row = {'stage': stage, 'answers': answers, 'carto_answer': carto, 'jobs': jobs}
    write(lane / f'whole-successor-{stage}.json', row)
    return row


def answer_body(value):
    """Compare all answer fields, normalizing only the implicit complete discriminator.

    FastMCP's retained CallToolResult model includes resultType=complete; the
    actual HTTP serializer omits that default field. This is not lost content.
    """
    value = json.loads(json.dumps(value))
    if 'resultType' in value:
        assert value.pop('resultType') == 'complete', 'unexpected retained result discriminator'
    value.get('_meta', {}).pop('workflowy-nexus/invocation', None)
    if not value.get('_meta'):
        value.pop('_meta', None)
    return value


# @beacon[
#   id=windows-whole-work@verify,
#   slice_labels=nexus-loading-flow,nexus--mcp-api,ra-carto-jobs,mci-harness,
#   kind=ast,
#   comment=Joins complete retained wire answers actual recursive effect counts generic terminal persistence real Cartographer body finalizer retry publication and natural OS exit to exact-successor recovery; missing owners or terminal-only stand-ins fail independently.,
# ]
def verify(record):
    from windows_wsl_clients import rpc_value
    events, state, effects = record['events'], record['state'], record['effects']
    old, exits = record['old'], record['exits']
    assert effects and all(row['commit'] == old['daemon']['commit'] and row['pid'] == old['pid'] and row['held'] for row in effects)
    assert [row['label'] for row in effects].count('sync') == 1
    assert [row['label'] for row in effects].count('async') == 1
    assert [row['label'] for row in effects].count('child') == 2
    assert any(row['label'] == 'carto' for row in effects)
    assert state['joined_pending_before_release']
    for field, code, outcome in (('conflict', 'invocation_key_conflict', 'not_sent'),
                                  ('unknown', 'upstream_outcome_unknown', 'unknown'),
                                  ('refused', 'restarting', 'not_sent')):
        error = rpc_value(state[field])['error']
        assert error['code'] == code and error['outcome'] == outcome
    assert all(row['SO_LINGER_reset'] and not row['reply_read'] for row in state['lost_observers'])
    for required in ('receipt-entered', 'generic-pending', 'generic-running', 'generic-terminal-entered',
                     'generic-completed', 'carto-finalizer-entered', 'carto-finalizer-completed',
                     'fetch-failed', 'fetch-held', 'carto-publication'):
        assert required in events, required
    generic = events['generic-completed']['record']
    assert generic['status'] == 'completed' and generic['result']['success'] and generic['result']['nodes_created'] == 2
    assert generic['invocation_id'] == state['keys']['async'] and 'payload' not in generic
    assert events['carto-finalizer-completed']['terminal']['status'] in ('completed', 'completed_with_warnings')
    assert all(row['lifecycle']['phase'] == 'draining' for row in state['persistence_hold_events'])
    assert not events['fetch-held']['tasks'] and events['fetch-held']['drain_snapshot']['carto_final_delivery']
    assert any(row['state'] == 'published' and row['receipt']['adopted'] and row['receipt']['new_fetch']
               for row in events['carto-publication']['records'])
    assert events['fetch-failed']['qpc'] < events['fetch-held']['qpc'] < events['carto-publication']['qpc']
    assert rpc_value(state['sync_answer'])['detail']['nodes_created'] == 2
    for name in ('sync', 'async', 'carto'):
        receipt = events['receipt-' + state['keys'][name]]['record']
        assert receipt['instance_id'] == old['instance_id'] and receipt['classification'] == 'completed'
        if name != 'carto':
            expected = state['sync_answer'] if name == 'sync' else state['async_launch']
            assert answer_body(receipt['result']) == answer_body(expected)
    for row in record['successors']:
        assert answer_body(row['answers']['sync']) == answer_body(state['sync_answer'])
        assert answer_body(row['answers']['async']) == answer_body(state['async_launch'])
        assert row['jobs']['async']['job_id'] == generic['job_id']
        assert row['jobs']['async']['status'] == 'completed' and row['jobs']['async']['result'] == generic['result']
        assert row['jobs']['carto']['status'] in ('completed', 'completed_with_warnings')
        original_carto = events['receipt-' + state['keys']['carto']]['record']['result']
        assert answer_body(row['carto_answer']) == answer_body(original_carto)
        for name, answer in (*row['answers'].items(), ('carto', row['carto_answer'])):
            meta = answer['_meta']['workflowy-nexus/invocation']
            assert meta == {'protocol': 1, 'invocation_id': state['keys'][name], 'state': 'completed',
                            'replayed': True, 'retained': True}
    old_exit = next(row for row in exits if row['pid'] == old['pid'])
    assert old_exit['exited'] and old_exit['exit_code'] == 0 and old_exit['process_handle_observation']
    for name in ('generic-completed', 'carto-finalizer-completed', 'carto-publication'):
        assert events[name]['wall_time_ns'] // 100 + 116444736000000000 < old_exit['exit_filetime']
    return record


def collect(lane):
    if (lane / 'semantic-jobs-completed.json').exists():
        return collect_semantic_jobs(lane)
    native = json.loads((lane / 'result.json').read_text(encoding='utf-8-sig'))
    old = native['old']
    events = {row['event']: row for path in lane.glob(f'whole-*-{old["pid"]}.json')
              for row in [json.loads(path.read_text(encoding='utf-8'))]}
    record = dict(old=old, state=json.loads((lane / 'whole-completed.json').read_text(encoding='utf-8')), events=events,
                  effects=[json.loads(line) for line in (lane / 'whole-effects.jsonl').read_text(encoding='utf-8').splitlines()],
                  successors=[json.loads((lane / f'whole-successor-{stage}.json').read_text(encoding='utf-8')) for stage in ('same', 'successor')],
                  exits=[json.loads(line) for line in (lane / 'actual-interpreter-exits.jsonl').read_text(encoding='utf-8').splitlines()])
    verify(record)
    write(lane / 'independent-whole-work-oracle.json', record)
    return record


# @beacon[
#   id=windows-whole-work@semantic-jobs,
#   slice_labels=nexus-loading-flow,ra-carto-jobs,mci-harness,
#   kind=ast,
#   comment=Runs the real public map consumer through retained same-key lost-answer recovery active-list adoption and successful symbol discovery before holding a genuine failing FILE body across drain; only private upstream data delivery faults and release barriers are injected.,
# ]
async def begin_semantic_jobs(lane):
    from oc_common import WorkflowyHTTP
    from test_observer_budget_real import SemanticMapObservations
    from windows_wsl_clients import await_file, rpc_value
    _, ids = corpus(lane)
    state = {'semantic_jobs': True, 'maps': {}, 'initial_symbols': {}}
    observer = SemanticMapObservations().__enter__()
    state['_observer'] = observer
    try:
        for case in ('lost', 'adopt', 'failed'):
            symbol = 'c143_' + case + '_first'
            async with WorkflowyHTTP() as peer:
                state['initial_symbols'][case] = rpc_value(await peer._send_tool('beacon', {
                    'verb': 'resolve', 'params': {'source_handle': symbol}}))
            await observer.start(case, ids[case], symbol)
            await await_file(lane / ('whole-' + case + '-entered'), 120)
            if case == 'failed':
                break
            for owner in ('body', 'persistence'):
                (lane / ('whole-release-' + owner + '-' + case)).write_text('ordinary accepted semantic work release')
            state['maps'][case] = await observer.finish(case)
        write(lane / 'semantic-jobs-started.json', {key: value for key, value in state.items() if not key.startswith('_')})
        return state
    except BaseException:
        await close_semantic_jobs(lane, state)
        raise


async def close_semantic_jobs(lane, state):
    """Release private gates before joining framing; cancellation never earns credit."""
    observer = state.pop('_observer', None)
    for case in ('lost', 'adopt', 'failed'):
        for owner in ('body', 'persistence'):
            (lane / ('whole-release-' + owner + '-' + case)).write_text('ordinary release or failed-test cleanup')
    (lane / 'whole-release-refresh').write_text('ordinary release or failed-test cleanup')
    if observer is not None:
        try:
            await asyncio.gather(*observer.tasks.values(), return_exceptions=True)
        finally:
            write(lane / 'semantic-jobs-observed-partial.json', {case: {
                key: value for key, value in row.items() if not key.startswith('_')}
                for case, row in observer.rows.items()})
            observer.__exit__(None, None, None)


async def finish_semantic_jobs(lane, state, old):
    from windows_wsl_clients import await_file
    try:
        (lane / 'whole-release-body-failed').write_text('drain entered; release the actual first committed response')
        entered = lane / f'whole-failed-finalizer-entered-{old["pid"]}.json'
        await await_file(entered, 120)
        state['failure_finalizer_hold'] = json.loads(entered.read_text())
        (lane / 'whole-release-persistence-failed').write_text('ordinary failed-job terminal persistence release')
        held = lane / f'whole-fetch-held-{old["pid"]}.json'
        await await_file(held, 120)
        state['failure_delivery_hold'] = json.loads(held.read_text())
        (lane / 'whole-release-refresh').write_text('retry the real failed-job final publication normally')
    except BaseException:
        await close_semantic_jobs(lane, state)
        raise
    # A new public status read may be refused during drain. Keep its original
    # observer alive while the independent accepted child and interpreter exit;
    # collect it on the actual successor, never hold that exit waiting for it.
    write(lane / 'semantic-jobs-released.json', {key: value for key, value in state.items() if not key.startswith('_')})
    return state


async def semantic_job_successor(lane, stage, state):
    from oc_common import WorkflowyHTTP
    from windows_wsl_clients import rpc_value
    if '_observer' in state:
        try:
            state['maps']['failed'] = await state['_observer'].finish('failed')
        finally:
            await close_semantic_jobs(lane, state)
        write(lane / 'semantic-jobs-completed.json', state)
    result = {'stage': stage, 'jobs': {}, 'answers': {}}
    async with WorkflowyHTTP() as peer:
        for case, row in state['maps'].items():
            arguments = {'verb': 'map.refresh', 'params': {'node_handle': row['handle'], 'mode': 'file',
                '_nexus': {'protocol': 1, 'invocation_id': row['invocation_id'], 'intent': 'recover'}}}
            result['answers'][case] = await peer._send_tool('beacon', arguments)
            result['jobs'][case] = rpc_value(await peer._send_tool('system', {
                'verb': 'job.status', 'params': {'job_id': row['job_id'], 'view': 'detail'}}))
    write(lane / ('semantic-jobs-successor-' + stage + '.json'), result)
    return result


# @beacon[
#   id=windows-whole-work@verify-semantic-jobs,
#   slice_labels=nexus-loading-flow,ra-carto-jobs,mci-harness,
#   kind=ast,
#   comment=Requires distinct real map keys job identities original receipts actual effects source journals failure terminalization final publication and exact-successor readback before natural interpreter exit; no terminal flag or fixture delivery can replace these witnesses.,
# ]
def verify_semantic_jobs(record):
    import hashlib
    from test_observer_budget_real import verify_semantic_map_observations
    state, events, old = record['state'], record['events'], record['old']
    verify_semantic_map_observations(state['maps'])
    assert all(value.get('match_count', 0) == 0 for value in state['initial_symbols'].values())
    assert len({row['job_id'] for row in state['maps'].values()}) == 3
    assert len({row['invocation_id'] for row in state['maps'].values()}) == 3
    for case, row in state['maps'].items():
        effects = [item for item in record['effects'] if item['label'] == case]
        assert len(effects) == (1 if case == 'failed' else 2)
        assert all(item['held'] and item['pid'] == old['pid'] for item in effects)
        entered, complete = events[case + '-finalizer-entered'], events[case + '-finalizer-completed']
        assert entered['job_id'] == complete['job_id'] == row['job_id']
        assert complete['terminal']['status'] == ('failed' if case == 'failed' else 'completed')
        assert complete['artifacts']
        for path, facts in complete['artifacts'].items():
            data = bytes.fromhex(facts['hex'])
            assert len(data) == facts['bytes'] and hashlib.sha256(data).hexdigest() == facts['sha256']
        paths = complete['artifacts']
        assert any('_file_refresh_' in path and path.endswith('.json') and 'journal' not in path for path in paths)
        assert any('journal' in path for path in paths)
        receipt = events['receipt-' + row['invocation_id']]['record']
        assert receipt['classification'] == 'completed' and receipt['instance_id'] == old['instance_id']
        for successor_row in record['successors']:
            answer = successor_row['answers'][case]
            assert answer_body(answer) == answer_body(receipt['result'])
            assert answer['_meta']['workflowy-nexus/invocation']['replayed']
            status = successor_row['jobs'][case]
            assert status.get('job_id', status.get('id')) == row['job_id']
            assert status['status'] == complete['terminal']['status']
    assert events['semantic-upstream-failure']['held']
    from windows_semantic_qualification import diagnostic_counts
    counts = diagnostic_counts(events['semantic-policy-before']['policy'],
        events['failed-finalizer-completed']['policy'], 'client.reconcile', 'create.failed')
    assert counts == {'seen': 1, 'emitted': 1, 'debug_muted': 0, 'cut': 0}
    assert state['failure_finalizer_hold']['lifecycle']['phase'] == 'draining'
    assert state['failure_delivery_hold']['drain_snapshot']['carto_final_delivery']
    assert events['fetch-failed']['qpc'] < events['fetch-held']['qpc']
    publications = [item for name, item in events.items() if name.startswith('carto-publication-')]
    for row in state['maps'].values():
        assert any(obligation['job_id'] == row['job_id'] and obligation['state'] == 'published'
                   and obligation['receipt']['adopted'] and obligation['receipt']['new_fetch']
                   for item in publications for obligation in item['records'])
    exited = next(row for row in record['exits'] if row['pid'] == old['pid'])
    assert exited['exited'] and exited['exit_code'] == 0 and exited['process_handle_observation']
    assert all(item['wall_time_ns'] // 100 + 116444736000000000 < exited['exit_filetime'] for item in publications)
    return record


def collect_semantic_jobs(lane):
    import sys
    sys.path.insert(0, str(Path(os.environ['NEXUS_WSL_COMPANION_ROOT']) / 'scripts'))
    native = json.loads((lane / 'result.json').read_text(encoding='utf-8-sig'))
    old = native['old']
    events = {row['event']: row for path in lane.glob(f'whole-*-{old["pid"]}.json')
              for row in [json.loads(path.read_text(encoding='utf-8'))]}
    record = dict(old=old, state=json.loads((lane / 'semantic-jobs-completed.json').read_text()), events=events,
        effects=[json.loads(line) for line in (lane / 'whole-effects.jsonl').read_text(encoding='utf-8').splitlines()],
        successors=[json.loads((lane / ('semantic-jobs-successor-' + stage + '.json')).read_text())
                    for stage in ('same', 'successor')],
        exits=[json.loads(line) for line in (lane / 'actual-interpreter-exits.jsonl').read_text().splitlines()])
    write(lane / 'independent-semantic-jobs-oracle.json', record)
    verify_semantic_jobs(record)
    return record
