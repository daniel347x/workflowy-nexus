"""Portable oracle controls and exact saved-native whole-work qualification."""
from __future__ import annotations

import copy
import asyncio
import json
import os
from pathlib import Path

import pytest

import windows_whole_work as whole


def model():
    """Construction input only; never reported as actual native work evidence."""
    state = {'keys': {name: name for name in ('sync', 'async', 'carto')},
             'joined_pending_before_release': True,
             'persistence_hold_events': [{'lifecycle': {'phase': 'draining'}}] * 3,
             'lost_observers': [{'reply_read': False, 'SO_LINGER_reset': True}] * 3}
    wire = lambda value: {'structuredContent': value}
    state.update({field: wire({'error': {'code': code, 'outcome': outcome}})
                  for field, code, outcome in (('conflict', 'invocation_key_conflict', 'not_sent'),
                     ('unknown', 'upstream_outcome_unknown', 'unknown'), ('refused', 'restarting', 'not_sent'))})
    state['sync_answer'] = wire({'detail': {'nodes_created': 2}})
    state['async_launch'] = wire({'job': {'id': 'etch-construction'}})
    carto_answer = wire({'job': {'id': 'carto-construction'}})
    for name, answer in (('sync', state['sync_answer']), ('async', state['async_launch']), ('carto', carto_answer)):
        answer['_meta'] = {'workflowy-nexus/invocation': {'protocol': 1, 'invocation_id': name,
                           'state': 'completed', 'replayed': True, 'retained': True}}
    generic = {'job_id': 'etch-construction', 'status': 'completed', 'invocation_id': 'async',
               'result': {'success': True, 'nodes_created': 2}}
    names = ('receipt-entered', 'generic-pending', 'generic-running', 'generic-terminal-entered',
             'generic-completed', 'carto-finalizer-entered', 'carto-finalizer-completed',
             'fetch-failed', 'fetch-held', 'carto-publication')
    events = {name: {'wall_time_ns': 1, 'qpc': i} for i, name in enumerate(names)}
    events['generic-completed']['record'] = generic
    events['carto-finalizer-completed']['terminal'] = {'status': 'completed'}
    events['fetch-held'].update(tasks=[], drain_snapshot={'carto_final_delivery': True})
    events['carto-publication']['records'] = [{'state': 'published', 'receipt': {'adopted': True, 'new_fetch': True}}]
    for name in ('sync', 'async', 'carto'):
        events['receipt-' + name] = {'record': {'instance_id': 'old', 'classification': 'completed',
            'result': copy.deepcopy(state['sync_answer'] if name == 'sync' else state['async_launch'] if name == 'async' else carto_answer)}}
    return {'old': {'pid': 1, 'instance_id': 'old', 'daemon': {'commit': 'fixture construction'}},
            'state': state, 'events': events,
            'effects': [{'label': name, 'commit': 'fixture construction', 'pid': 1, 'held': ['grant']}
                        for name in ('sync', 'async', 'child', 'child', 'carto')],
            'successors': [{'answers': {'sync': state['sync_answer'], 'async': state['async_launch']},
                           'carto_answer': carto_answer,
                           'jobs': {'async': generic, 'carto': {'status': 'completed'}}}] * 2,
            'exits': [{'pid': 1, 'exited': True, 'exit_code': 0, 'process_handle_observation': True,
                       'exit_filetime': 116444736000000100}]}


def test_whole_work_oracle_construction():
    whole.verify(model())


@pytest.mark.parametrize('fault', ['body', 'child', 'pending', 'terminal', 'finalizer', 'delivery',
                                  'publication', 'recovery', 'carto-recovery', 'identity', 'exit', 'unknown', 'refusal'])
def test_whole_work_oracle_rejects_missing_responsibility(fault):
    saved = os.environ.get('NEXUS_WHOLE_WORK_SAVED_RECORD')
    record = json.loads(Path(saved).read_text()) if saved else model()
    broken = copy.deepcopy(record)
    if fault == 'body':
        broken['effects'] = [row for row in broken['effects'] if row['label'] != 'sync']
    elif fault == 'child':
        broken['effects'] = [row for row in broken['effects'] if row['label'] != 'child']
    elif fault == 'pending':
        broken['events'].pop('generic-running')
    elif fault == 'terminal':
        broken['events'].pop('generic-completed')
    elif fault == 'finalizer':
        broken['events'].pop('carto-finalizer-entered')
    elif fault == 'delivery':
        broken['events']['fetch-held']['drain_snapshot']['carto_final_delivery'] = False
    elif fault == 'publication':
        broken['events']['carto-publication']['records'][0]['receipt']['adopted'] = False
    elif fault == 'recovery':
        broken['successors'][0]['answers']['sync'] = {'structuredContent': {'different': True}}
    elif fault == 'carto-recovery':
        broken['successors'][0]['carto_answer']['structuredContent']['job']['id'] = 'another job is not recovery'
    elif fault == 'identity':
        broken['effects'][0]['commit'] = 'not the release in hand'
    elif fault == 'exit':
        broken['exits'][0]['exited'] = False
    else:
        broken['state']['unknown' if fault == 'unknown' else 'refused']['structuredContent']['error']['outcome'] = 'completed'
    with pytest.raises(AssertionError):
        whole.verify(broken)


def test_retained_complete_discriminator_is_the_only_implicit_wire_default():
    wire = {'content': [{'type': 'text', 'text': 'complete original answer'}], 'structuredContent': {'result': [1, 2]}}
    assert whole.answer_body({**wire, 'resultType': 'complete'}) == whole.answer_body(wire)
    assert whole.answer_body(wire)['content'] == wire['content']
    with pytest.raises(AssertionError):
        whole.answer_body({**wire, 'resultType': 'other'})


def test_whole_work_corpus_is_private_and_path_bound(tmp_path):
    nodes, ids = whole.corpus(tmp_path)
    assert len(nodes) == len(ids) == 4
    assert next(row for row in nodes if row['id'] == ids['folder'])['note'] == f'Root: {tmp_path}'
    assert next(row for row in nodes if row['id'] == ids['file'])['parent_id'] == ids['folder']


def test_private_upstream_reads_explicit_utf8_not_the_windows_codec(tmp_path, monkeypatch):
    value = {'one': {'name': '🐍 whole-source.py', 'note': '雪'}}
    whole.write(tmp_path / 'whole-upstream.json', value)
    original = Path.read_text
    def windows_default(path, *args, **kwargs):
        kwargs.setdefault('encoding', 'cp1252')
        return original(path, *args, **kwargs)
    monkeypatch.setattr(Path, 'read_text', windows_default)
    assert whole.upstream_nodes(tmp_path) == value


@pytest.mark.parametrize('case', ['lost', 'failed', 'header'])
def test_semantic_private_upstream_preserves_effect_then_raises_original_failure(tmp_path, monkeypatch, case):
    """Portable construction of the private HTTP boundary, not real admission proof."""
    from types import SimpleNamespace
    from workflowy_mcp import generic_jobs, invocations
    from workflowy_mcp import mutation_locks
    monkeypatch.setenv('D2_SEMANTIC_JOB_QUALIFICATION', '1')
    monkeypatch.setattr(invocations.InvocationStore, 'retain', invocations.InvocationStore.retain)
    monkeypatch.setattr(generic_jobs.GenericJobStore, 'write', generic_jobs.GenericJobStore.write)
    monkeypatch.setattr(mutation_locks, 'held_mutation_lock_regions',
                        lambda: [SimpleNamespace(kind='fixture only', key='not a native grant')])
    client = SimpleNamespace(_client=None, base_url='https://127.0.0.1:9/api')
    server = SimpleNamespace(get_client=lambda: client, _finalize_carto_task=None, _finish_carto_final_batch=None,
        daemon_lifecycle=SimpleNamespace(active_lifecycle=lambda: SimpleNamespace(snapshot=lambda: {'phase': 'running'})))
    whole.configure(server, tmp_path)
    _, ids = whole.corpus(tmp_path)
    (tmp_path / ('whole-release-body-' + case)).touch()
    async def run():
        peer = server.get_client()._client
        try:
            if case == 'header':
                task = asyncio.create_task(peer.post('/nodes/' + ids['lost'], json={'note': 'Path: semantic-lost.py\nLINE COUNT: 5'}))
                try:
                    await asyncio.sleep(.05)
                    assert task.done(), 'the FILE header write was incorrectly held as a semantic CREATE body'
                finally:
                    (tmp_path / 'whole-release-body-carto').touch()
                    await task
                return
            first = await peer.post('/nodes', json={'parent_id': ids[case], 'name': 'First semantic node 雪'})
            assert first.status_code == 200
            if case == 'failed':
                with pytest.raises(RuntimeError, match='original private upstream create failure'):
                    await peer.post('/nodes', json={'parent_id': ids[case], 'name': 'Second semantic node'})
            else:
                assert (await peer.post('/nodes', json={'parent_id': ids[case], 'name': 'Second semantic node'})).status_code == 200
        finally:
            await peer.aclose()
    asyncio.run(run())
    rows = whole.upstream_nodes(tmp_path)
    if case == 'header':
        assert rows[ids['lost']]['note'].endswith('LINE COUNT: 5')
        assert not (tmp_path / 'whole-carto-entered').exists()
        return
    assert len(rows) == (1 if case == 'failed' else 2)
    assert any(row['name'] == 'First semantic node 雪' for row in rows.values())
    effects = [json.loads(line) for line in (tmp_path / 'whole-effects.jsonl').read_text().splitlines()]
    assert all(row['label'] == case for row in effects)
    assert (tmp_path / ('whole-' + case + '-entered')).exists()
    if case == 'failed':
        assert len(effects) == 1 and (tmp_path / ('whole-semantic-upstream-failure-' + str(os.getpid()) + '.json')).exists()


def test_saved_semantic_jobs_keep_actual_recovery_artifacts_delivery_and_exit(monkeypatch):
    saved = os.environ.get('NEXUS_SEMANTIC_JOBS_SAVED_RECORD')
    if not saved:
        pytest.skip('explicit saved semantic-job input unavailable')
    import sys
    monkeypatch.syspath_prepend(str(Path(os.environ['NEXUS_WSL_COMPANION_ROOT']) / 'scripts'))
    record = json.loads(Path(saved).read_text())
    whole.verify_semantic_jobs(record)
    for fault in ('key', 'intent', 'adoption', 'sentinel', 'failure', 'effects', 'source', 'journal', 'delivery', 'exit'):
        broken = copy.deepcopy(record)
        maps = broken['state']['maps']
        if fault in ('key', 'intent'):
            wire = [row for row in maps['lost']['wire_attempts'] if row['arguments']['verb'] == 'map.refresh']
            wire[-1]['arguments']['params']['_nexus']['invocation_id' if fault == 'key' else 'intent'] = 'changed'
        elif fault == 'adoption':
            maps['adopt']['lines'] = []
        elif fault == 'sentinel':
            maps['lost']['calls'] = [row for row in maps['lost']['calls'] if row['verb'] != 'resolve']
        elif fault == 'failure':
            broken['events']['failed-finalizer-completed']['terminal']['status'] = 'completed'
        elif fault == 'effects':
            broken['effects'] = [row for row in broken['effects'] if row['label'] != 'failed']
        elif fault in ('source', 'journal'):
            artifacts = broken['events']['failed-finalizer-completed']['artifacts']
            broken['events']['failed-finalizer-completed']['artifacts'] = {
                key: value for key, value in artifacts.items() if ('journal' not in key if fault == 'journal' else '_file_refresh_' not in key)}
        elif fault == 'delivery':
            broken['state']['failure_delivery_hold']['drain_snapshot']['carto_final_delivery'] = False
        else:
            broken['exits'][0]['exit_code'] = 1
        with pytest.raises(AssertionError):
            whole.verify_semantic_jobs(broken)


def test_failed_whole_observer_releases_before_client_transaction_join(tmp_path, monkeypatch):
    import sys
    import types
    import windows_wsl_clients
    class Peer:
        count = 0
        def __init__(self):
            self.index = Peer.count
            Peer.count += 1
        async def __aenter__(self):
            return self
        async def __aexit__(self, *args):
            if self.index == 0:
                assert (tmp_path / 'whole-release-persistence').exists(), 'context exit reached a held transaction'
        async def _send_tool(self, *args):
            return {}
    async def joined(*args):
        await whole.gate(tmp_path, 'persistence')
        return {'original': 'completed without cancellation'}
    async def missing(*args):
        raise AssertionError('controlled missing terminal observation')
    monkeypatch.setitem(sys.modules, 'oc_common', types.SimpleNamespace(WorkflowyHTTP=Peer))
    monkeypatch.setattr(whole, 'recover', joined)
    monkeypatch.setattr(windows_wsl_clients, 'await_file', missing)
    state = {'params': {'sync': {}, 'async': {}}, 'keys': {'sync': 's', 'async': 'a', 'unknown': 'u', 'refused': 'r'}}
    with pytest.raises(AssertionError, match='controlled missing terminal'):
        asyncio.run(whole.finish(tmp_path, tmp_path, state, {'pid': 1}))
    assert all((tmp_path / ('whole-release-' + name)).exists() for name in ('body', 'persistence', 'refresh'))


def test_saved_whole_work_matches_explicit_native_source():
    saved = os.environ.get('NEXUS_WHOLE_WORK_SAVED_RECORD')
    if not saved:
        pytest.skip('explicit saved native whole-work input unavailable')
    path = Path(saved)
    source = json.loads((path.parent / 'source-manifest.json').read_text())
    assert source['commit'] == os.environ['NEXUS_WHOLE_WORK_SAVED_COMMIT']
    assert source['tree_hash'] == os.environ['NEXUS_WHOLE_WORK_SAVED_TREE']
    whole.verify(json.loads(path.read_text()))
