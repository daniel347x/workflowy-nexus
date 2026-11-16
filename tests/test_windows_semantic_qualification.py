"""Portable semantic construction and independent-oracle sensitivity.

These controls are not native evidence. The actual execution remains the one
existing serial Windows/WSL lane with its explicit semantic selector.
"""
import asyncio
import hashlib
import json
import os
from pathlib import Path
import types

import pytest

import windows_fixture_cache
import windows_semantic_qualification as semantic


def test_semantic_saved_payload_keeps_real_nodes_and_pins_nonempty_work(monkeypatch, tmp_path):
    monkeypatch.setenv('D2_SEMANTIC_QUALIFICATION', '1')
    original = {'snapshot_timestamp': '2026-11-03T00:00:00Z', 'nodes_export': {
        'nodes': [{'id': 'retained-real-node', 'name': 'not emitted', 'note': 'unchanged'}]}}
    source = tmp_path / 'saved.json'
    source.write_text(json.dumps(original))
    before = source.read_bytes()
    payload, live, archives, descriptor, stamp = windows_fixture_cache.fixture_payload(source, with_metadata=True)
    nodes, expected = semantic.corpus()
    assert descriptor['semantic'] == expected
    assert payload['nodes'][0] == original['nodes_export']['nodes'][0] and source.read_bytes() == before
    assert payload['nodes'][-len(nodes):] == nodes and len(live) == 222 + len(nodes)
    assert stamp == original['snapshot_timestamp'] and len(archives) == 20


def test_actual_cartographer_parser_reads_the_pinned_nested_source(tmp_path):
    path = tmp_path / 'semantic-input.py'
    path.write_bytes(semantic.SOURCE.encode())
    result = semantic.parse(tmp_path)
    assert result['qualnames'] == semantic.QUALNAMES
    assert result['source_bytes'] == len(semantic.SOURCE.encode())
    assert result['source_sha256'] == hashlib.sha256(path.read_bytes()).hexdigest()
    assert result['outline'] and result['completed_qpc'] >= result['started_qpc']
    path.write_text('def different(): pass\n')
    with pytest.raises(AssertionError, match='input drifted'):
        semantic.parse(tmp_path)


def test_real_nonempty_renderers_use_private_vocabulary_and_preserve_dock_boundary(monkeypatch, tmp_path):
    from coherence_harness import make_boundary_capable
    from workflowy_mcp import server
    from workflowy_mcp.client.api_client_nexus import WorkFlowyClientNexus
    from workflowy_mcp import daemon_output
    nodes, _ = semantic.corpus()
    client = WorkFlowyClientNexus.__new__(WorkFlowyClientNexus)
    client._get_nodes_export_cache_nodes = lambda: [dict(node) for node in nodes]
    client = make_boundary_capable(client, nodes=nodes)
    monkeypatch.setattr(server, 'get_client', lambda: client)
    monkeypatch.setattr(daemon_output, 'current_output_owner', lambda: types.SimpleNamespace(path='portable-control'))
    dummy = types.SimpleNamespace(mcp=types.SimpleNamespace(tool=lambda **kwargs: lambda fn: fn))
    semantic.configure(dummy, tmp_path)
    monkeypatch.setattr(server, '_resolve_note_session_config', dummy._resolve_note_session_config)
    monkeypatch.setattr(server, '_read_anchor_dock_vocabulary', dummy._read_anchor_dock_vocabulary)
    result = asyncio.run(semantic.render(server))
    assert result['oracle']['glimpse']['bytes'] > result['oracle']['dock']['bytes'] > 0
    assert '雪' in result['glimpse']['markdown']


def synthetic(root):
    """Model records deliberately marked by their caller, never a native pass."""
    nodes, descriptor = semantic.corpus()
    ids = descriptor['ids']
    raw = {'markdown': '\n'.join(node['name'] + '\n' + node['note'] for node in nodes),
           'rows': [{'uuid': node['id']} for node in nodes],
           'render_spec': {'root_uuid': ids['root']}}
    dock = {'markdown': '\n'.join(node['name'] + '\n' + node['note'] for node in nodes if node['id'] in {ids[key] for key in ('dock', 'leaf', 'nested')}),
            'rows': [{'uuid': ids[key]} for key in ('dock', 'leaf', 'nested')],
            'render_spec': {'root_uuid': ids['dock'], 'descend_policy': 'stop_at_child_anchors'}}
    oracle = semantic.check_renders(raw, dock)
    parsed = {'qualnames': semantic.QUALNAMES, 'source_sha256': descriptor['source_sha256']}
    instances = [{'pid': 100 + index, 'instance_id': f'instance-{index}'} for index in range(3)]
    no_console = {'uoi_flags': 0, 'console_oracles': {'get_console_process_list_count': 0,
        'get_console_process_list_error': 6, 'fresh_conout_opened': False, 'fresh_conout_error': 6}}
    lifecycle = {'phase': 'draining'}
    body = {'pid': 100, 'qpc': 1, 'renders': {'glimpse': raw, 'dock': dock, 'oracle': oracle}, 'parse': parsed,
        'policy': {'sources': {'fixture.semantic': {'body': {'seen': 1, 'emitted': 1},
                   'success': {'seen': 1, 'cut': 1, 'emitted': 0}}}}}
    delivery = json.dumps({'parse': parsed}).encode()
    gc_row = {'started_qpc': 2., 'completed_qpc': 3., 'duration_s': 1., 'owner': 'workflowy_mcp.broker_protocol.gc_logs'}
    metrics = {'startup_gc': [gc_row], 'tagged_post_replies': [{'monotonic': 5.}],
        'refreshes': [{'started_qpc': 4., 'completed_qpc': 5., 'duration_s': 1., 'status': None, 'node_count': 50000}]}
    # The old interpreter's model log completes no cache refresh (no
    # 'Refreshed /nodes-export cache (' line); each successor pairs its one
    # recovery refresh line with its own measured row. verify() joins each
    # per-PID final metrics file against exactly those log lines.
    old_metrics = {**metrics, 'refreshes': []}
    wsl = {'semantic_samples': [{'stage': stage, **identity, 'glimpse': raw, 'dock': dock, 'parse': parsed, 'oracle': oracle}
        for stage, identity in zip(('old', 'same', 'successor'), instances)],
        'semantic_finalizer_hold': {'identity': {**instances[0], 'phase': 'draining'}, 'response_qpc': 3},
        'cold': {'native_start': {'qpc': 1., 'frequency': 1.}, 'metrics': old_metrics},
        'successors': [{'metrics': {**metrics, 'pid': 101}}, {'metrics': {**metrics, 'pid': 102}}]}
    records = {'result.json': dict(zip(('old', 'same_version', 'successor'), instances)), 'wsl-result.json': wsl,
        'semantic-body-completed-100.json': body,
        'semantic-body-entered-100.json': {**no_console, 'lifecycle': lifecycle},
        'semantic-finalizer-entered-100.json': {**no_console, 'qpc': 2, 'lifecycle': lifecycle},
        'semantic-delivery-completed-100.json': {'qpc': 4, 'bytes': len(delivery), 'sha256': hashlib.sha256(delivery).hexdigest()},
        'semantic-finalizer-completed-100.json': {**no_console, 'qpc': 5, 'wall_time_ns': 1000, 'lifecycle': lifecycle}}
    (root / 'semantic-delivery.json').write_bytes(delivery)
    (root / 'job-completed').write_text('completed')
    (root / 'logs').mkdir()
    exits = []
    for identity in instances:
        pid = identity['pid']
        records[f'native-final-{pid}.json'] = dict(
            old_metrics if identity is instances[0] else metrics, pid=pid)
        records[f'semantic-early-{pid}.json'] = {**no_console, 'pid': pid, 'server_imported': False,
            'output_imported': False, 'channels': {name: {'handle': handle, 'file_id_hex': f'file-{pid}', 'granted_access': 4,
                'path': f'C:\\own\\workflowy-mcp-server-{pid}.log'} for name, handle in (('stdout', 10), ('stderr', 11))},
            'read_lifetime_handles': [12], 'delete_file_error': 32}
        records[f'semantic-late-{pid}.json'] = {**no_console, 'pid': pid, 'managed_retired': True, 'worker_alive': False}
        data = semantic.EARLY
        if pid == 100:
            data += semantic.BODY + b'U02-SEMANTIC-MANAGED\n' + semantic.FINALIZER + semantic.DELIVERY
        else:
            data += b'Refreshed /nodes-export cache (recovery): adopted epoch 1, 50000 nodes, base C:\\own in 1.0s index[counts:views_indexed=2]\n'
        (root / 'logs' / f'workflowy-mcp-server-{pid}.log').write_bytes(data + semantic.LATE)
        exits.append({'pid': pid, 'exited': True, 'exit_code': 0, 'process_handle_observation': True,
            'post_exit_delete_sharing_released': True, 'creation_filetime': 1, 'exit_filetime': 116444736000000020})
    for name, value in records.items():
        (root / name).write_text(json.dumps(value))
    (root / 'actual-interpreter-exits.jsonl').write_text(''.join(json.dumps(row) + '\n' for row in exits))


@pytest.mark.parametrize('fault', [None, 'empty', 'missing-note', 'dock-leak', 'wrong-pid', 'wrong-instance',
    'wrong-parse', 'wrong-source', 'premature-delivery', 'finalizer-not-draining', 'wrong-exit', 'too-early-exit',
    'missing-gc', 'gc-before-stopwatch', 'missing-refresh', 'wrong-file', 'overwrite', 'no-lifetime',
    'console-list', 'fresh-conout', 'live-worker', 'lost-body', 'duplicate-late', 'silent-output', 'lost-cut',
    'missing-refresh-line', 'missing-refresh-count'])
def test_semantic_oracle_rejects_independent_corruptions(tmp_path, fault):
    synthetic(tmp_path)

    def change(name, mutate):
        path = tmp_path / name
        value = json.loads(path.read_text())
        mutate(value)
        path.write_text(json.dumps(value))

    if fault in ('empty', 'missing-note', 'dock-leak', 'wrong-pid', 'wrong-instance', 'wrong-parse', 'wrong-source',
                 'premature-delivery', 'missing-gc', 'gc-before-stopwatch', 'missing-refresh', 'missing-refresh-count'):
        def corrupt(value):
            sample = value['semantic_samples'][0]
            if fault == 'empty': sample['glimpse']['markdown'] = '(empty)'
            elif fault == 'missing-note': sample['glimpse']['markdown'] = sample['glimpse']['markdown'].replace('U02 alpha body', 'lost')
            elif fault == 'dock-leak': sample['dock']['markdown'] += 'U02 nested private body'
            elif fault == 'wrong-pid': sample['pid'] += 1
            elif fault == 'wrong-instance': sample['instance_id'] = 'foreign'
            elif fault == 'wrong-parse': sample['parse']['qualnames'] = []
            elif fault == 'wrong-source': sample['parse']['source_sha256'] = 'foreign'
            elif fault == 'premature-delivery': value['semantic_finalizer_hold']['response_qpc'] = 10
            elif fault == 'missing-gc': value['cold']['metrics']['startup_gc'] = []
            elif fault == 'gc-before-stopwatch': value['cold']['native_start']['qpc'] = 3
            elif fault == 'missing-refresh-count': value['successors'][0]['metrics']['refreshes'][0]['node_count'] = 1
            else: value['successors'][0]['metrics']['refreshes'] = []
        change('wsl-result.json', corrupt)
    elif fault == 'finalizer-not-draining':
        change('semantic-finalizer-entered-100.json', lambda value: value['lifecycle'].update(phase='running'))
    elif fault in ('wrong-exit', 'too-early-exit'):
        path = tmp_path / 'actual-interpreter-exits.jsonl'
        rows = [json.loads(line) for line in path.read_text().splitlines()]
        rows[0]['exit_code' if fault == 'wrong-exit' else 'exit_filetime'] = 1
        path.write_text(''.join(json.dumps(row) + '\n' for row in rows))
    elif fault in ('wrong-file', 'overwrite', 'no-lifetime', 'console-list', 'fresh-conout'):
        def corrupt(value):
            if fault == 'wrong-file': value['channels']['stderr']['file_id_hex'] = 'other'
            elif fault == 'overwrite': value['channels']['stdout']['granted_access'] |= 2
            elif fault == 'no-lifetime': value['read_lifetime_handles'] = []
            elif fault == 'console-list': value['console_oracles']['get_console_process_list_count'] = 1
            else: value['console_oracles']['fresh_conout_opened'] = True
        change('semantic-early-100.json', corrupt)
    elif fault == 'live-worker':
        change('semantic-late-100.json', lambda value: value.update(worker_alive=True))
    elif fault == 'lost-cut':
        change('semantic-body-completed-100.json', lambda value: value['policy']['sources']['fixture.semantic']['success'].update(cut=0))
    elif fault in ('lost-body', 'duplicate-late', 'silent-output'):
        path = tmp_path / 'logs/workflowy-mcp-server-100.log'
        data = path.read_bytes()
        path.write_bytes(data.replace(semantic.BODY, b'') if fault == 'lost-body' else
                         data + (semantic.LATE if fault == 'duplicate-late' else b'U02-SEMANTIC-SILENT'))
    elif fault == 'missing-refresh-line':
        path = tmp_path / 'logs/workflowy-mcp-server-101.log'
        path.write_bytes(semantic.EARLY + semantic.LATE)
    if fault:
        with pytest.raises(AssertionError):
            semantic.verify(tmp_path)
    else:
        assert len(semantic.verify(tmp_path)['files']) == 3


def test_saved_fetch_gate_holds_the_real_folder_final_delivery_attempt(monkeypatch, tmp_path):
    """Model replay of the focused FOLDER-across-drain delivery race.

    The C157-c Leg 1 native focused run showed the FOLDER job's final delivery
    starting inside the finalizer's own tail; the first Leg 2 repair keyed on
    the observer's NEXUS_SEMANTIC_ONLY_CASE selector, which the daemon process
    never inherits (windows_restart_real.ps1 forwards only the D2 flags), so
    the real publication still passed through untouched. The hold contract now
    travels in the shared lane: begin_semantic_jobs publishes the hold cases
    before any job starts, and the daemon-side gate joins them with the
    finalizer-entered markers. Construction model, never a native pass.
    """
    import asyncio
    import windows_whole_work

    def record(job_id, state='reserved'):
        row = {'job_id': job_id, 'state': state}
        return types.SimpleNamespace(job_id=job_id, state=state, snapshot=lambda: dict(row))

    def model_server(obligations=()):
        return types.SimpleNamespace(
            _carto_final_live_attempts={'fixture-live-attempt'},
            _carto_final_obligations={row.job_id: row for row in obligations},
            _carto_inprocess_tasks={},
            _daemon_drain_snapshot=lambda: {'carto_final_delivery': True})

    job = 'carto-refresh-folder-model'
    # The daemon-side environment: only the D2 flag is forwarded, never the
    # observer's case selector.
    monkeypatch.setenv('D2_SEMANTIC_JOB_QUALIFICATION', '1')
    monkeypatch.delenv('NEXUS_SEMANTIC_ONLY_CASE', raising=False)
    (tmp_path / 'whole-delivery-hold-cases.json').write_text(json.dumps({'cases': ['folder']}))
    (tmp_path / f'whole-folder-finalizer-entered-{os.getpid()}.json').write_text(
        json.dumps({'job_id': job}))

    async def run():
        server = model_server([record(job, 'reserved')])
        with pytest.raises(RuntimeError, match='first final fetch failure'):
            await windows_whole_work.saved_fetch_gate(server, tmp_path)
        assert (tmp_path / f'whole-fetch-failed-{os.getpid()}.json').exists()
        held = asyncio.ensure_future(windows_whole_work.saved_fetch_gate(server, tmp_path))
        await asyncio.sleep(.05)
        assert not held.done(), 'the live final-delivery attempt must be held'
        row = json.loads((tmp_path / f'whole-fetch-held-{os.getpid()}.json').read_text(encoding='utf-8'))
        assert row['drain_snapshot']['carto_final_delivery']
        assert [item['job_id'] for item in row['obligations']] == [job]
        (tmp_path / 'whole-release-refresh').write_text('observer release')
        await held
    asyncio.run(run())

    # The pinned native failure mode: without the lane hold contract the
    # daemon-side gate cannot identify the delivery and passes through.
    bare = tmp_path / 'bare'
    bare.mkdir()
    asyncio.run(windows_whole_work.saved_fetch_gate(model_server([record(job, 'reserved')]), bare))
    assert not any(bare.glob('whole-fetch-*'))


def test_saved_fetch_gate_skips_early_deliveries_and_keeps_failure_family_hold(monkeypatch, tmp_path):
    """Model of six-family delivery selection; construction only, never native.

    An early delivery whose reserved batch carries no hold-eligible job must
    pass through untouched; the batch carrying the completed md-failed job is
    held, and the original whole-work hold without the semantic-job selector
    is unchanged.
    """
    import asyncio
    import windows_whole_work

    def record(job_id, state='reserved'):
        row = {'job_id': job_id, 'state': state}
        return types.SimpleNamespace(job_id=job_id, state=state, snapshot=lambda: dict(row))

    def model_server(obligations):
        return types.SimpleNamespace(
            _carto_final_live_attempts={'fixture-live-attempt'},
            _carto_final_obligations={row.job_id: row for row in obligations},
            _carto_inprocess_tasks={},
            _daemon_drain_snapshot=lambda: {'carto_final_delivery': True})

    early, final, legacy = (tmp_path / name for name in ('early', 'final', 'legacy'))
    for path in (early, final, legacy):
        path.mkdir()
        (path / 'whole-delivery-hold-cases.json').write_text(
            json.dumps({'cases': ['failed', 'md-failed']}))
    (final / f'whole-md-failed-finalizer-entered-{os.getpid()}.json').write_text(
        json.dumps({'job_id': 'md-failed-job'}))
    monkeypatch.setenv('D2_SEMANTIC_JOB_QUALIFICATION', '1')
    monkeypatch.delenv('NEXUS_SEMANTIC_ONLY_CASE', raising=False)
    asyncio.run(windows_whole_work.saved_fetch_gate(model_server([record('folder-job')]), early))
    assert not any(early.glob('whole-fetch-*')), 'an early delivery without a failure-family job must not be held'

    async def held_delivery():
        server = model_server([record('folder-job'), record('md-failed-job')])
        with pytest.raises(RuntimeError, match='first final fetch failure'):
            await windows_whole_work.saved_fetch_gate(server, final)
        held = asyncio.ensure_future(windows_whole_work.saved_fetch_gate(server, final))
        await asyncio.sleep(.05)
        assert not held.done()
        row = json.loads((final / f'whole-fetch-held-{os.getpid()}.json').read_text(encoding='utf-8'))
        assert {item['job_id'] for item in row['obligations']} == {'folder-job', 'md-failed-job'}
        (final / 'whole-release-refresh').write_text('observer release')
        await held
    asyncio.run(held_delivery())

    monkeypatch.delenv('D2_SEMANTIC_JOB_QUALIFICATION', raising=False)
    with pytest.raises(RuntimeError, match='first final fetch failure'):
        asyncio.run(windows_whole_work.saved_fetch_gate(model_server([]), legacy))
    assert (legacy / f'whole-fetch-failed-{os.getpid()}.json').exists()


def test_saved_semantic_native_evidence():
    """Verifier-only recheck of the exact executed source, never a native rerun."""
    value = os.environ.get('NEXUS_SEMANTIC_SAVED_RECORD')
    if not value:
        pytest.skip('explicit saved semantic native record unavailable')
    lane = Path(value)
    source = json.loads((lane / 'source-manifest.json').read_text())
    assert source['commit'] == '3833ec512bd9840b3fee9ddafd9b575a2bcc1aab'
    assert source['head_tree'] == source['tree_hash'] == '7fcbfb839fea3e9d0069c4943f25a06f4a5f95be'
    result = semantic.verify(lane)
    (lane / 'independent-semantic-oracle.json').write_text(json.dumps(result, ensure_ascii=False, indent=2))
    assert len(result['files']) == len(result['semantic_samples']) == 3
