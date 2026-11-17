"""TEST ONLY: nonempty render/parse work in the existing native/WSL lane.

The cache, renderers, parser and whole-work coordinator are the real product
owners. Only upstream data/configuration and the accepted fixture's release
points are private. No account write, map refresh or second launcher is used.
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import os
from pathlib import Path
import sys
import time
import uuid

TAG = 'u02-semantic-dock'
SOURCE = '''def semantic_outer(value: str) -> str:
    """A real nested Cartographer parse, without an upstream write."""
    def semantic_inner():
        return value + " semantic child"
    return semantic_inner()

class SemanticRenderer:
    def render(self, value: str) -> str:
        return semantic_outer(value)
'''
QUALNAMES = ['semantic_outer', 'semantic_outer.semantic_inner',
             'SemanticRenderer', 'SemanticRenderer.render']
EARLY = b'U02-SEMANTIC-EARLY\n'
BODY = b'U02-SEMANTIC-BODY\n'
FINALIZER = b'U02-SEMANTIC-FINALIZER\xfe\n'
DELIVERY = b'U02-SEMANTIC-DELIVERY\n'
LATE = b'U02-SEMANTIC-LATE\xff\n'
_owner = None


def diagnostic_counts(before, after, source, template):
    """Copied logical deltas, independent of physical canonical readback."""
    left = before['sources'].get(source, {}).get(template, {})
    right = after['sources'].get(source, {}).get(template, {})
    return {key: right.get(key, 0) - left.get(key, 0)
            for key in ('seen', 'emitted', 'debug_muted', 'cut')}


# @beacon[
#   id=windows-semantic-qualification@diagnostic-matrix,
#   slice_labels=nexus-loading-flow,mci-harness,
#   kind=ast,
#   comment=Exercises actual installed archive invoker Scry export resolver and reconcile diagnostic boundaries with private data task-local store selection and inert I/O; records real scope resolution full outcomes provenance journal failures and DEBUG-off retirement without manually marking service or successful scope completion.,
# ]
async def diagnostic_matrix(server, lane):
    """Private data/fault providers around real owners, not native-model execution.

    Each archive has its own immutable synthetic records. A task-local accessor
    selects that store only for these calls; unrelated native traffic delegates
    to the original accessor. No served state or notice resolution is authored
    by this apparatus. Returned/raised final errors are explicit fixture faults
    AFTER the real reader and resolver served their complete result.
    """
    import copy
    import httpx
    from contextvars import ContextVar
    from workflowy_mcp import archive_store, diagnostic_policy as policy
    from workflowy_mcp.archive_context import current_archive_context
    from workflowy_mcp.client.api_client_etch import WorkFlowyClientEtch, export_nodes_impl
    from workflowy_mcp.client.api_client_nexus import WorkFlowyClientNexus
    from workflowy_mcp.coherence.cache_view import CacheView, CacheViewPublisher
    from workflowy_mcp.coherence.operation_cache import cache_operation_boundary
    from workflowy_mcp.mcp_api_registry import OperationSpec
    from workflowy_mcp.node_archive import build_archive_document, serialize_archive

    root = lane / 'diagnostic-matrix'
    root.mkdir(exist_ok=False)
    original_store = archive_store.get_archive_store
    selected = ContextVar('fixture_diagnostic_archive_store', default=None)
    before = policy.output_snapshot()
    assert before['debug_enabled'] is False
    rows = []

    def task_store():
        return selected.get() or original_store()

    async def one(label, case='success', nested=False, inherited=False):
        folder = root / label
        folder.mkdir()
        uid = str(uuid.uuid5(uuid.NAMESPACE_URL, 'C114/archive/' + label))
        live_id = str(uuid.uuid5(uuid.NAMESPACE_URL, 'C114/live/' + label))
        # AP handles exercise the real provenance path; DF-20's exact-UUID
        # structured-provenance assertions are neither removed nor repaired.
        core = ('D' + hashlib.sha256(label.encode()).hexdigest()[:9]).upper()
        handle = '[ap:' + core + ']'
        records = [{'id': uid, 'parent_id': live_id, 'name': handle + ' private archive',
                    'note': 'Preserved archive body 雪\nsecond line', 'priority': 0},
                   {'id': str(uuid.uuid5(uuid.NAMESPACE_URL, uid)), 'parent_id': uid,
                    'name': 'Private child', 'note': 'Preserved child body', 'priority': 0}]
        document = build_archive_document(records,
            nest=WorkFlowyClientEtch.__new__(WorkFlowyClientEtch)._build_hierarchy,
            node_id=uid, name='private archive', description=None,
            exported_at='2026-11-03T00:00:00Z',
            source_cache={'epoch_number': 1, 'epoch_id': 'fixture', 'adopted_sequence': 0})
        archive = folder / 'archive.json'
        encoded = serialize_archive(document).encode()
        if case != 'unresolved':
            archive.write_bytes(encoded)
        store = archive_store.ArchiveStore(folder_provider=lambda: str(folder))
        view = CacheView.build(epoch_number=0, epoch_id='C114-private-data', adopted_sequence=0,
            nodes_export={'nodes': [{'id': live_id, 'name': 'Private live parent', 'note': 'Live body', 'parent_id': None}]},
            account_scope_id=None)
        publisher = CacheViewPublisher(view)
        client = WorkFlowyClientNexus.__new__(WorkFlowyClientNexus)
        client._cache_view_publisher = publisher
        client._capture_view_and_dirty = lambda: (publisher.capture(), frozenset() if case == 'clean-archive' else frozenset({'*'}))
        client._coherence_boundary_status = lambda: None
        upstream_requests = []
        async def forbidden_upstream(request):
            upstream_requests.append({'method': request.method, 'url': str(request.url)})
            raise AssertionError('private diagnostic read attempted an upstream request')
        client._client = httpx.AsyncClient(base_url='http://127.0.0.1:9',
                                           transport=httpx.MockTransport(forbidden_upstream))
        token = selected.set(store)
        attempts, outcomes = [], []

        async def handler():
            context = current_archive_context()
            trace = {'mode': context.mode if context else None,
                     'reason': context.reason if context else None}
            attempts.append(trace)
            try:
                value = await client.workflowy_scry(live_id if case == 'dirty-live' else handle)
                trace['reader_result'] = copy.deepcopy(value)
                if context:
                    trace['served'] = [vars(item) for item in context.state.served]
                if context and context.reason == 'automatic':
                    if nested:
                        trace['nested'] = await one(label + '-inner', 'returned-error')
                    if inherited:
                        async def child():
                            try:
                                await export_nodes_impl(client, 'C114 inherited missing node')
                            except Exception as error:
                                return {'type': type(error).__name__, 'message': str(error)}
                            raise AssertionError('inherited missing read unexpectedly succeeded')
                        trace['inherited'] = await asyncio.create_task(child())
                    if case == 'returned-error':
                        value = {'success': False, 'error': 'C114 returned failure ' + label, 'reader_result': value}
                    elif case == 'raised-error':
                        raise RuntimeError('C114 raised failure ' + label)
                    elif case == 'unknown-outcome':
                        value = None
                outcomes.append(value)
                trace['outcome'] = copy.deepcopy(value)
                return value
            except Exception as error:
                trace['error'] = {'type': type(error).__name__, 'message': str(error)}
                outcomes.append(error)
                if case == 'vanished' and context and context.mode == 'fallback':
                    assert context.state.rerun_requested, 'real resolver did not request fallback'
                    archive.unlink()
                    store.ensure_loaded()
                    trace['archive_removed_after_gate'] = True
                raise
            finally:
                if context:
                    trace['rerun_requested'] = context.state.rerun_requested
                    trace['served'] = [vars(item) for item in context.state.served]

        spec = OperationSpec(family='node', verb='scry', summary='Private reader fault boundary',
            side_effects=('pure_read',), async_mode='never',
            params_schema={'type': 'object', 'properties': {}, 'additionalProperties': False},
            returns={'type': 'object'}, examples=(), related=(), handler=handler, cache_backed=True)
        result = None
        try:
            async with cache_operation_boundary(client, 'C114 private diagnostic data'):
                try:
                    if case == 'unscoped':
                        result = await export_nodes_impl(client, handle)
                    else:
                        result = await server._mcp_archive_operation_invoker(spec, {}, handler)
                    assert result is outcomes[-1], 'invoker changed the selected result object'
                    result = {'returned': result}
                except Exception as error:
                    if case != 'unscoped':
                        assert error is outcomes[-1], 'invoker replaced the selected exception'
                    result = {'raised': {'type': type(error).__name__, 'message': str(error)}}
            if case in ('returned-error', 'raised-error'):
                policy.record_event('C114 genuine final failure ' + label,
                    source_id='fixture.diagnostic', template_id='final_failure', severity='ERROR')
            remaining = archive.read_bytes() if archive.exists() else None
            assert remaining is None or remaining == encoded
            row = {'label': label, 'case': case, 'handle': handle, 'uuid': uid,
                   'attempts': attempts, 'result': result, 'archive_path': str(archive),
                   'archive_sha256': hashlib.sha256(encoded).hexdigest(),
                   'archive_bytes': len(encoded), 'archive_unchanged': remaining == encoded,
                   'input_records': records, 'upstream_requests': upstream_requests}
            rows.append(row)
            return row
        finally:
            selected.reset(token)
            await client._client.aclose()

    archive_store.get_archive_store = task_store
    try:
        for case in ('success', 'returned-error', 'raised-error', 'unknown-outcome', 'vanished', 'unresolved',
                     'unscoped', 'dirty-live', 'clean-archive'):
            await one(case, case)
        await asyncio.gather(one('concurrent-success'), one('concurrent-error', 'returned-error'))
        await one('nested-success', nested=True)
        await one('inherited-success', inherited=True)
    finally:
        archive_store.get_archive_store = original_store
    after = policy.output_snapshot()
    result = {'pid': os.getpid(), 'rows': rows,
              'counts': diagnostic_counts(before, after, 'client.export', 'client.export.live_cache_miss'),
              'before': before, 'after': after,
              'scope_restored': policy._archive_scope.get() is None,
              'store_accessor_restored': archive_store.get_archive_store is original_store,
              'product_paths': {name: module.__file__ for name, module in
                  [('policy', policy), ('archive_store', archive_store), ('server', server)]},
              'premise': 'Actual native owners with private cache/archive providers and controlled final outcome faults; no API writes or manual scope resolution.'}
    write_json(root / 'd1.json', result)
    verify_diagnostic_matrix(result)
    return result


def verify_diagnostic_matrix(record):
    """Require observed service and full selected results, not warning silence alone."""
    assert record['scope_restored'] and record['store_accessor_restored']
    assert record['counts'] == {'seen': 13, 'emitted': 9, 'debug_muted': 4, 'cut': 0}
    rows = {row['label']: row for row in record['rows']}
    assert len(rows) == 14
    for row in rows.values():
        assert row['upstream_requests'] == []
        assert row['archive_unchanged'] == (row['case'] not in ('vanished', 'unresolved'))
        if row['case'] in ('vanished', 'unresolved', 'unscoped'):
            assert row['result']['raised']['type'] == 'NetworkError'
            assert len(row['attempts']) == int(row['case'] != 'unscoped')
        elif row['case'] == 'dirty-live':
            assert len(row['attempts']) == 1 and row['result']['returned']['root']['note'] == 'Live body'
        else:
            assert len(row['attempts']) == 2
            final = row['attempts'][-1]
            assert final['mode'] == 'include' and final['reason'] == 'automatic'
            assert final['served'] and final['served'][0]['uuid'] == row['uuid']
            reader = final['reader_result']
            if row['case'] != 'raised-error':
                assert row['result']['returned'] == final['outcome']
            assert reader['root']['note'] == row['input_records'][0]['note']
            assert reader['node_count'] == 2 and reader['children'][0]['note'] == 'Preserved child body'
            if row['case'] == 'raised-error':
                assert row['result']['raised']['type'] == 'RuntimeError'
            elif row['case'] == 'returned-error':
                assert row['result']['returned']['success'] is False
                assert row['result']['returned']['reader_result'] == reader
            elif row['case'] == 'unknown-outcome':
                assert row['result'] == {'returned': None}
            else:
                assert row['result']['returned'] == reader
    assert rows['vanished']['attempts'][0]['archive_removed_after_gate']


# @beacon[
#   id=windows-semantic-qualification@reconcile-diagnostic-matrix,
#   slice_labels=nexus-loading-flow,mci-harness,
#   kind=ast,
#   comment=Runs the actual reconcile loop driver generator source writer and paths-only sink with inert private callbacks; healthy journal bytes missing-journal failure re-entry actual mutation failure and unknown KEEP stay separate from DEBUG-off trace retirement and native whole-work acceptance.,
# ]
async def reconcile_diagnostic_matrix(lane):
    """Native-capable diagnostic-boundary proof, not a live or full Cartographer job."""
    import copy
    from workflowy_mcp import diagnostic_policy as policy
    from workflowy_mcp.carto_job_runtime import CartoJobContext, carto_job_scope
    from workflowy_mcp.client import carto_reconcile_cpu as cpu, api_client_nexus as nexus
    from workflowy_mcp.client.workflowy_move_reconcile import reconcile_tree
    root = lane / 'reconcile-diagnostic-matrix'
    root.mkdir(exist_ok=False)
    before = policy.output_snapshot()
    assert before['debug_enabled'] is False
    rows = []
    for case in ('healthy', 'journal-missing', 'update-failed'):
        folder = root / case
        folder.mkdir()
        source = [{'id': 'old', 'name': 'Private node', 'note': 'new body 雪'}]
        expected_source = json.dumps(source, indent=2, ensure_ascii=False).replace('\n', os.linesep).encode()
        artifact = nexus._write_carto_file_artifact('source', {
            'job_dir': str(folder), 'file_node_id': case, 'source_path': 'private.py',
            'source_json': source, 'trace_buffer': []})
        source_path = Path(artifact['source_json_path'])
        journal = folder / 'journal.json'
        if case != 'journal-missing':
            journal.write_text('{"entries": [], "semantic": "kept"}', encoding='utf-8')
        sink = cpu.CartoDiagnosticSink(debug_path=Path(artifact['debug_path']),
                                       journal_path=journal, trace_buffer=[])
        effects = []

        async def listing(parent):
            return []

        async def export(parent):
            return {'nodes': [{'id': 'root', 'name': 'Private root', 'children_status': 'complete'},
                              {'id': 'old', 'parent_id': 'root', 'name': 'Private node', 'note': 'old body'}]}

        async def update(*args, **kwargs):
            effects.append({'operation': 'update', 'args': args, 'kwargs': kwargs})
            if case == 'update-failed':
                raise RuntimeError('C114 original update callback failure')

        async def forbidden(*args, **kwargs):
            raise AssertionError('fixture source does not authorize create, move or delete')

        context = CartoJobContext(job_file=folder / 'not-a-real-job.json', job_dir=folder,
            log_file=None, job_control=None, diagnostic_sink=sink)
        case_before = policy.output_snapshot()
        try:
            with carto_job_scope(context):
                result = await reconcile_tree(copy.deepcopy(source), 'root', listing,
                    forbidden, update, forbidden, forbidden, export_nodes=export,
                    skip_delete_bulk_export_wait=True)
            outcome = {'returned': result}
        except RuntimeError as error:
            outcome = {'raised': {'type': type(error).__name__, 'message': str(error)}}
        case_after = policy.output_snapshot()
        assert sink.finish_trace(True) is None and sink.trace_buffer == []
        data = source_path.read_bytes()
        assert data == expected_source
        journal_bytes = journal.read_bytes() if journal.exists() else None
        rows.append({'case': case, 'outcome': outcome, 'effects': effects,
            'source_path': str(source_path), 'source_bytes_hex': data.hex(),
            'source_sha256': hashlib.sha256(data).hexdigest(),
            'journal_bytes_hex': journal_bytes.hex() if journal_bytes is not None else None,
            'journal': json.loads(journal_bytes) if journal_bytes is not None else None,
            'journal_failure': diagnostic_counts(case_before, case_after, 'client.reconcile', 'journal_append_failed'),
            'update_failure': diagnostic_counts(case_before, case_after, 'client.reconcile', 'update.failed'),
            'trace_exists': Path(artifact['debug_path']).exists()})
    # The actual sink, with no trusted origin, must retain this lookalike once.
    unknown_before = policy.output_snapshot()
    assert cpu.CartoDiagnosticSink().append_batch((('log', 'C114 unknown reconcile diagnostic', 'fixture'),)) is None
    unknown_after = policy.output_snapshot()
    after = policy.output_snapshot()
    result = {'pid': os.getpid(), 'rows': rows,
        'unknown': diagnostic_counts(unknown_before, unknown_after, 'client.reconcile.compatibility', 'unattributed'),
        'before': before, 'after': after,
        'trace_files': [str(path) for path in root.rglob('*.log')],
        'source_module': nexus.__file__, 'driver_module': sys.modules[reconcile_tree.__module__].__file__,
        'premise': 'Actual driver, generator, disk source/journal and sink; inert private callback effects, no API or executing product job.'}
    write_json(root / 'result.json', result)
    verify_reconcile_diagnostics(result)
    return result


def verify_reconcile_diagnostics(record):
    """Semantic preservation and original failure edges precede silence assertions."""
    assert record['unknown'] == {'seen': 1, 'emitted': 1, 'debug_muted': 0, 'cut': 0}
    assert record['trace_files'] == []
    assert not record['after']['debug_enabled']
    rows = {row['case']: row for row in record['rows']}
    assert set(rows) == {'healthy', 'journal-missing', 'update-failed'}
    for row in rows.values():
        data = bytes.fromhex(row['source_bytes_hex'])
        assert hashlib.sha256(data).hexdigest() == row['source_sha256']
        assert json.loads(data)[0]['note'] == 'new body 雪'
        assert len(row['effects']) == 1 and row['effects'][0]['operation'] == 'update'
        assert not row['trace_exists']
    assert rows['healthy']['outcome'] == rows['journal-missing']['outcome'] == {'returned': None}
    assert rows['healthy']['journal']['semantic'] == 'kept'
    entries = rows['healthy']['journal']['entries']
    assert [(entry['op'], entry['status'], entry['node_id'], entry['resumability_safe'])
            for entry in entries] == [('update', 'started', 'old', False), ('update', 'completed', 'old', True)]
    assert [entry['message'] for entry in entries] == [
        'node operation UPDATE started for node old - RESUMABILITY UNSAFE until update completes',
        'node operation UPDATE completed for node old - RESUMABILITY SAFE']
    assert all(isinstance(entry['timestamp'], str) and entry['timestamp'] for entry in entries)
    assert rows['journal-missing']['journal_bytes_hex'] is None
    # The original generator journals both started and completed. Both actual
    # failures must survive; they are not duplicate copies of one operation.
    assert rows['journal-missing']['journal_failure'] == {'seen': 2, 'emitted': 2, 'debug_muted': 0, 'cut': 0}
    assert rows['update-failed']['outcome'] == {'raised': {
        'type': 'RuntimeError', 'message': 'C114 original update callback failure'}}
    assert rows['update-failed']['update_failure'] == {'seen': 1, 'emitted': 1, 'debug_muted': 0, 'cut': 0}
    assert rows['update-failed']['journal']['entries'] == [
        {**entries[0], 'timestamp': rows['update-failed']['journal']['entries'][0]['timestamp']}]


# @beacon[
#   id=windows-semantic-qualification@public-diagnostics,
#   slice_labels=nexus-loading-flow,mci-harness,
#   kind=ast,
#   comment=Traverses the actual public Node family dispatcher archive invoker reader and result finalizer with private cache and archive providers; records complete before-after outcomes provenance and real diagnostic decisions with explicit post-reader returned or raised faults and no authored served state; wider handle-form child-archive repeat and unresolved cases extend the same family without replacing the delivered four.,
# ]
async def public_diagnostic_matrix(server, lane):
    """Public-family software proof; no native transport or model-executor claim."""
    import copy
    import httpx
    from unittest.mock import patch
    from workflowy_mcp import archive_store, diagnostic_policy as policy
    from workflowy_mcp.archive_context import current_archive_context
    from workflowy_mcp.client.api_client_etch import WorkFlowyClientEtch
    from workflowy_mcp.client.api_client_nexus import WorkFlowyClientNexus
    from workflowy_mcp.coherence.cache_view import CacheView, CacheViewPublisher
    from workflowy_mcp.node_archive import build_archive_document, serialize_archive
    root = lane / 'public-diagnostic-matrix'
    root.mkdir()
    parent = '80f4d377-90df-40e6-b8d5-bdc86b380237'
    uid = '37d4d21b-f168-4e13-b2de-684c07f2249d'
    child = '7b4a866b-4c1b-48f2-983b-9d08c96c441e'
    records = [dict(id=uid, parent_id=parent, name='[ap:C143D1] Private archived root',
                    note='Complete archived root 雪\nsecond line', priority=0),
               dict(id=child, parent_id=uid, name='Private archived child',
                    note='Complete archived child', priority=0)]
    document = build_archive_document(records, nest=WorkFlowyClientEtch.__new__(WorkFlowyClientEtch)._build_hierarchy,
        node_id=uid, name='Private archived root', description=None, exported_at='2026-11-03T00:00:00Z',
        source_cache={'epoch_number': 1, 'epoch_id': 'private-public-d1', 'adopted_sequence': 0})
    encoded = serialize_archive(document).encode()
    archive = root / 'archive.json'
    archive.write_bytes(encoded)
    store = archive_store.ArchiveStore(folder_provider=lambda: str(root))
    view = CacheView.build(epoch_number=0, epoch_id='C143-public-private', adopted_sequence=0,
        nodes_export={'nodes': [dict(id=parent, name='Private live root', note='Complete live body', parent_id=None)]},
        account_scope_id=None)
    publisher = CacheViewPublisher(view)
    client = WorkFlowyClientNexus.__new__(WorkFlowyClientNexus)
    client._cache_view_publisher = publisher
    client._capture_view_and_dirty = lambda: (publisher.capture(), frozenset({'*'}))
    client._coherence_boundary_status = lambda: None
    requests = []
    async def forbidden_upstream(request):
        requests.append({'method': request.method, 'url': str(request.url)})
        raise AssertionError('private public diagnostic attempted an upstream request')
    client._client = httpx.AsyncClient(base_url='http://127.0.0.1:9', transport=httpx.MockTransport(forbidden_upstream))
    original_scry = client.workflowy_scry
    original_finalizer = server._mcp_operation_result_finalizer
    rows = []
    current = None
    async def observed_scry(*args, **kwargs):
        context = current_archive_context()
        value = await original_scry(*args, **kwargs)
        current['reader_results'].append(copy.deepcopy(value))
        if context is not None and context.reason == 'automatic':
            if current['case'] == 'returned-error':
                return {'success': False, 'error': 'C143 actual reader followed by controlled returned failure', 'reader_result': value}
            if current['case'] == 'raised-error':
                raise RuntimeError('C143 actual reader followed by controlled raised failure')
        return value
    def observed_finalizer(spec, value):
        context = current_archive_context()
        item = {'operation': spec.canonical_name, 'before': copy.deepcopy(value),
                'served_before': [vars(entry) for entry in context.state.served] if context else []}
        current['finalizers'].append(item)
        result = original_finalizer(spec, value)
        item['after'] = copy.deepcopy(result)
        return result
    try:
        with patch.object(archive_store, 'get_archive_store', return_value=store), \
                patch.object(server, 'get_client', return_value=client), \
                patch.object(server, '_mcp_operation_result_finalizer', observed_finalizer), \
                patch.object(server, '_rate_limiter', None), \
                patch.object(client, 'workflowy_scry', observed_scry):
            for case in ('success', 'returned-error', 'raised-error', 'live'):
                current = {'case': case, 'reader_results': [], 'finalizers': []}
                before = policy.output_snapshot()
                current['result'] = await server.node('scry', {'root_handle': parent if case == 'live' else '[ap:C143D1]',
                                                              'allow_anchor_dock': True})
                after = policy.output_snapshot()
                current['counts'] = diagnostic_counts(before, after, 'client.export', 'client.export.live_cache_miss')
                rows.append(current)
            # Wider public-family D1/provenance cases: the same real dispatcher,
            # invoker, reader and finalizer through every public handle form of
            # the same archived root, an archived child, a repeat clean read and
            # a genuinely unresolved handle. None of these author served state.
            wide = []
            unresolved_handle = str(uuid.uuid5(uuid.NAMESPACE_URL, 'C157/public/unresolved'))
            for case, handle in (('uuid-handle', uid), ('prefix-handle', uid[:8]),
                                 ('archived-child', child), ('repeat-clean', '[ap:C143D1]'),
                                 ('unresolved', unresolved_handle)):
                current = {'case': case, 'reader_results': [], 'finalizers': []}
                before = policy.output_snapshot()
                current['result'] = await server.node('scry', {'root_handle': handle,
                                                               'allow_anchor_dock': True})
                after = policy.output_snapshot()
                current['counts'] = diagnostic_counts(before, after, 'client.export', 'client.export.live_cache_miss')
                wide.append(current)
    finally:
        await client._client.aclose()
    result = {'rows': rows, 'wide': wide, 'unresolved_handle': unresolved_handle,
              'records': records, 'requests': requests, 'archive_path': str(archive),
        'archive_unchanged': archive.read_bytes() == encoded, 'archive_sha256': hashlib.sha256(encoded).hexdigest(),
        'scope_restored': current_archive_context() is None and policy._archive_scope.get() is None,
        'premise': 'Public family and genuine dispatcher invoker reader and finalizer; private providers and controlled post-reader failures on Linux, not native transport. Wide cases add handle-form, archived-child, repeat-clean and unresolved coverage beside the delivered four; the exact-UUID structured-provenance omission remains archiving-owned DF-20.'}
    write_json(root / 'result.json', result)
    verify_public_diagnostics(result)
    return result


def verify_public_diagnostics(record):
    """Require finalizer provenance, full payloads and policy decisions independently."""
    assert record['scope_restored'] and record['archive_unchanged'] and record['requests'] == []
    rows = {row['case']: row for row in record['rows']}
    assert set(rows) == {'success', 'returned-error', 'raised-error', 'live'}
    for case, row in rows.items():
        assert row['counts'] == {'seen': int(case != 'live'), 'emitted': int(case in ('returned-error', 'raised-error')),
                                 'debug_muted': int(case == 'success'), 'cut': 0}
        result = row['result']
        if case in ('returned-error', 'raised-error'):
            assert result['success'] is False
        if case == 'raised-error':
            assert result['error']['code'] == 'operation_failed'
            assert 'controlled raised failure' in result['error']['message']
            assert row['finalizers'] == []
        else:
            assert len(row['finalizers']) == 1 and row['finalizers'][0]['operation'] == 'node.scry'
            finalizer = row['finalizers'][0]
            if case == 'returned-error':
                assert {key: value for key, value in result.items() if key != 'help'} == finalizer['after']
                assert result['help'] == "node(verb='describe', params={'of': 'scry', 'detail': 'full'})"
            else:
                assert finalizer['after'] == result
            if case == 'live':
                assert finalizer['before'] == result and finalizer['served_before'] == []
                assert result['root']['note'] == 'Complete live body'
            else:
                assert finalizer['served_before'] and result['archived']
                assert result['archive_warning'].startswith('⚠️⚠️⚠️ ARCHIVED NODE: NOT IN WORKFLOWY.')
                assert result['archived'][0]['uuid'] == record['records'][0]['id']
                assert result['archived'][0]['archive_file'] == record['archive_path']
                reader = result['reader_result'] if case == 'returned-error' else result
                assert reader['root']['note'] == record['records'][0]['note']
                assert reader['children'][0]['note'] == record['records'][1]['note']
                assert reader['node_count'] == 2
    wide = {row['case']: row for row in record['wide']}
    assert set(wide) == {'uuid-handle', 'prefix-handle', 'archived-child', 'repeat-clean', 'unresolved'}
    for case, row in wide.items():
        if case == 'unresolved':
            assert row['counts'] == {'seen': 1, 'emitted': 1, 'debug_muted': 0, 'cut': 0}
            assert row['result']['success'] is False
            assert row['result']['error']['code'] == 'operation_failed'
            assert 'nodes-export cache does not include requested node' in row['result']['error']['message']
            assert row['result']['operation'] == 'node.scry'
            assert row['reader_results'] == [] and row['finalizers'] == []
            continue
        result = row['result']
        assert len(row['finalizers']) == 1 and row['finalizers'][0]['operation'] == 'node.scry'
        assert row['finalizers'][0]['after'] == result
        if case in {'uuid-handle', 'archived-child'}:
            # DF-20 remains archiving-owned: exact-UUID fallback serves the
            # archived bytes without structured provenance, and its warning is
            # not demoted as a confirmed automatic archive invocation.
            assert row['counts'] == {'seen': 1, 'emitted': 1, 'debug_muted': 0, 'cut': 0}
            assert row['finalizers'][0]['served_before'] == []
            assert 'archived' not in result and 'archive_warning' not in result
        else:
            assert row['counts'] == {'seen': 1, 'emitted': 0, 'debug_muted': 1, 'cut': 0}
            assert result['archived'] and result['archived'][0]['uuid'] == record['records'][0]['id']
            assert result['archived'][0]['archive_file'] == record['archive_path']
            assert result['archive_warning'].startswith('⚠️⚠️⚠️ ARCHIVED NODE: NOT IN WORKFLOWY.')
        if case == 'archived-child':
            assert result['root']['note'] == record['records'][1]['note']
            assert result['node_count'] == 1 and result['children'] == []
        else:
            assert result['root']['note'] == record['records'][0]['note']
            assert result['node_count'] == 2
            assert result['children'][0]['note'] == record['records'][1]['note']
    assert wide['repeat-clean']['result'] == next(
        row for row in record['rows'] if row['case'] == 'success')['result']
    return record


def corpus():
    """Synthetic nodes only; the saved real nodes are neither changed nor read out."""
    keys = ('root', 'alpha', 'dock', 'leaf', 'nested', 'inside')
    ids = {key: str(uuid.uuid5(uuid.NAMESPACE_URL, 'daemon-fixes/u02/semantic/' + key)) for key in keys}
    values = (
        ('root', 'U02 Semantic Root', 'U02 root body with nonempty Markdown.', None),
        ('alpha', 'Markdown Alpha', 'U02 alpha body: **bold**, `code` and 雪.\n\n## Embedded heading\nU02 embedded body.', 'root'),
        ('dock', 'Semantic Dock #' + TAG, 'U02 dock body.', 'root'),
        ('leaf', 'Dock Leaf', 'U02 dock leaf body with a Markdown list.\n\n- first\n- second', 'dock'),
        ('nested', 'Nested Dock #' + TAG, 'U02 nested dock signpost.', 'dock'),
        ('inside', 'Inside Nested Dock', 'U02 nested private body.', 'nested'),
    )
    nodes = [{'id': ids[key], 'name': name, 'note': note, 'parent_id': ids.get(parent),
              'priority': number, 'createdAt': 1700000000 + number, 'modifiedAt': 1700000100 + number}
             for number, (key, name, note, parent) in enumerate(values)]
    return nodes, {'ids': ids, 'tag': TAG, 'source_sha256': hashlib.sha256(SOURCE.encode()).hexdigest(),
                   'source_bytes': len(SOURCE.encode()), 'expected_qualnames': QUALNAMES}


def write_json(path, value):
    temporary = path.with_suffix(path.suffix + '.tmp')
    temporary.write_text(json.dumps(value, ensure_ascii=False, indent=2), encoding='utf-8')
    temporary.replace(path)


def event(lane, name, **facts):
    row = {'event': name, 'pid': os.getpid(), 'qpc': time.perf_counter(),
           'wall_time_ns': time.time_ns(), **facts}
    write_json(lane / f'semantic-{name}-{os.getpid()}.json', row)
    return row


def late(lane):
    from windows_fixture_runtime import native_console_placement
    assert _owner is not None
    facts = native_console_placement()
    os.write(2, LATE)
    event(lane, 'late', managed_retired=_owner._finalized,
          worker_alive=_owner.file_thread.is_alive(), **facts)


# @beacon[
#   id=windows-semantic-qualification@bootstrap,
#   slice_labels=nexus-loading-flow,mci-harness,
#   kind=ast,
#   comment=Observes inherited append slots same-file identity lifetime protection and both console primitives before dependencies or server import; registers a small actual post-retirement late witness without repeating the delivered dump or stress workload.,
# ]
def bootstrap(lane):
    import atexit
    from windows_fixture_runtime import native_console_placement
    from windows_output_qualification import file_graph
    event(lane, 'early', server_imported='workflowy_mcp.server' in sys.modules,
          output_imported='workflowy_mcp.daemon_output' in sys.modules,
          **native_console_placement(), **file_graph())
    os.write(1, EARLY)
    atexit.register(late, lane)


def parse(lane):
    """Execute the shipped parser on separately pinned private source bytes."""
    import nexus_map_codebase
    source = lane / 'semantic-input.py'
    data = source.read_bytes()
    assert data == SOURCE.encode(), 'semantic parse input drifted from the pinned fixture'
    before = time.perf_counter()
    outline = nexus_map_codebase.parse_file_outline(str(source))
    names = []

    def visit(nodes):
        for node in nodes:
            if node.get('ast_qualname'):
                names.append(node['ast_qualname'])
            visit(node.get('children') or [])

    visit(outline)
    assert names == QUALNAMES, names
    encoded = json.dumps(outline, sort_keys=True, ensure_ascii=False).encode()
    return {'source_sha256': hashlib.sha256(data).hexdigest(), 'source_bytes': len(data),
            'qualnames': names, 'outline': outline, 'outline_sha256': hashlib.sha256(encoded).hexdigest(),
            'started_qpc': before, 'completed_qpc': time.perf_counter(),
            'parser_module': nexus_map_codebase.__file__}


def check_renders(raw, dock):
    """Require actual note bodies, canonical rows and the child-Dock boundary."""
    _, descriptor = corpus()
    ids = descriptor['ids']
    for value in (raw, dock):
        assert isinstance(value, dict) and isinstance(value.get('markdown'), str), value
        assert value['markdown'].strip() not in ('', '(empty)') and value['rows']
    assert {row['uuid'] for row in raw['rows']} == set(ids.values())
    assert {row['uuid'] for row in dock['rows']} == {ids[key] for key in ('dock', 'leaf', 'nested')}
    for token in ('U02 root body', 'U02 alpha body', '雪', 'U02 embedded body', 'U02 nested private body'):
        assert token in raw['markdown'], token
    assert 'U02 dock leaf body' in dock['markdown'] and 'U02 nested dock signpost' in dock['markdown']
    assert 'U02 nested private body' not in dock['markdown']
    assert raw['render_spec']['root_uuid'] == ids['root']
    assert dock['render_spec']['root_uuid'] == ids['dock']
    assert dock['render_spec']['descend_policy'] == 'stop_at_child_anchors'
    return {name: {'bytes': len(value['markdown'].encode()), 'physical_lfs': value['markdown'].count('\n'),
                   'sha256': hashlib.sha256(value['markdown'].encode()).hexdigest(),
                   'row_uuids': [row['uuid'] for row in value['rows']]}
            for name, value in (('glimpse', raw), ('dock', dock))}


async def render(server):
    """Accepted work captures its own cache view, not a second work admission."""
    from workflowy_mcp.coherence.operation_cache import cache_operation_boundary
    _, descriptor = corpus()
    async with cache_operation_boundary(server.get_client(), 'U02 accepted semantic fixture'):
        raw = await server._glimpse_run_impl(root_uuid=descriptor['ids']['root'], include_rows=True)
        internal = await server._anchor_dock_render_impl(descriptor['ids']['dock'])
        dock = server._shape_glimpse_family_return(internal, output_file=None, include_rows=True)
    return {'glimpse': raw, 'dock': dock, 'oracle': check_renders(raw, dock)}


# @beacon[
#   id=windows-semantic-qualification@configure,
#   slice_labels=nexus-loading-flow,mci-harness,
#   kind=ast,
#   comment=Supplies only inert extension vocabulary and a read-only parser tool after normal server import; public WSL renders still traverse the actual families cache boundaries renderer and output owner with no broker account or product-body replacement.,
# ]
def configure(server, lane):
    global _owner
    from workflowy_mcp.daemon_output import current_output_owner
    _owner = current_output_owner()
    assert _owner is not None

    async def note_config(target_tab=None):
        return [TAG], [], None, {'note_session_local_postfixes': ['local']}

    async def vocabulary(target_tab=None):
        return [TAG], {'local_postfixes': ['local']}

    server._resolve_note_session_config = note_config
    server._read_anchor_dock_vocabulary = vocabulary
    event(lane, 'configured', owner_path=_owner.path, fake_extension_vocabulary=TAG,
          real_renderers=True, real_parser=True, inert_broker=True)

    @server.mcp.tool(name='d2_semantic_parse')
    async def parse_tool() -> dict:
        from windows_fixture_runtime import native_output_inventory
        result = await asyncio.to_thread(parse, lane)
        return {'pid': os.getpid(), 'parse': result,
                'inventory': native_output_inventory('semantic-public-parse')}


# @beacon[
#   id=windows-semantic-qualification@accepted-work,
#   slice_labels=nexus-loading-flow,mci-harness,
#   kind=ast,
#   comment=Executes nonempty existing GLIMPSE Dock and Cartographer parse work inside the admitted fixture child after drain begins then separately holds its finalizer and exact delivery before completion; the unchanged coordinator must wait for all of it without a product timer.,
# ]
async def accepted_work(server, lane, ctl):
    from workflowy_mcp.diagnostic_policy import output_snapshot
    from windows_fixture_runtime import native_console_placement, native_output_inventory
    assert ctl.snapshot()['phase'] == 'draining'
    event(lane, 'body-entered', lifecycle=ctl.snapshot(), **native_console_placement())
    body = None
    try:
        rendered = await render(server)
        parsed = await asyncio.to_thread(parse, lane)
        os.write(1, BODY)
        server.log_event('U02-SEMANTIC-MANAGED', source_id='fixture.semantic', template_id='body')
        server.log_event('U02-SEMANTIC-SILENT', source_id='fixture.semantic', template_id='success', disposition='cut')
        await asyncio.to_thread(_owner.drain)
        body = event(lane, 'body-completed', renders=rendered, parse=parsed, lifecycle=ctl.snapshot(),
                     policy=output_snapshot(), inventory=native_output_inventory('semantic-draining-body'))
    finally:
        event(lane, 'finalizer-entered', lifecycle=ctl.snapshot(), **native_console_placement())
        while not (lane / 'semantic-release-finalizer').exists():
            await asyncio.sleep(.02)
        os.write(2, FINALIZER)
        # This is a fixture-owned delivery, not a product archive/job writer.
        if body is not None:
            delivered = json.dumps({'renders': body['renders'], 'parse': body['parse']},
                                   sort_keys=True, ensure_ascii=False).encode()
            path = lane / 'semantic-delivery.json'
            path.write_bytes(delivered)
            os.write(1, DELIVERY)
            event(lane, 'delivery-completed', bytes=len(delivered), sha256=hashlib.sha256(delivered).hexdigest(),
                  lifecycle=ctl.snapshot(), inventory=native_output_inventory('semantic-draining-finalizer'))
        event(lane, 'finalizer-completed', lifecycle=ctl.snapshot(), **native_console_placement())


def no_console(record):
    oracle = record['console_oracles']
    assert record['uoi_flags'] & 1 == 0
    assert oracle['get_console_process_list_count'] == 0 and oracle['get_console_process_list_error'] == 6
    assert not oracle['fresh_conout_opened'] and oracle['fresh_conout_error'] in (2, 6)


# @beacon[
#   id=windows-semantic-qualification@verify,
#   slice_labels=nexus-loading-flow,mci-harness,
#   kind=ast,
#   comment=Joins actual WSL semantic work finalization file bytes and natural exits to independent console facts; complete refresh lines must match every successful measured protected refresh including optional real Cartographer work rather than assuming zero old-process refreshes.,
# ]
def verify(lane):
    read = lambda name: json.loads((lane / name).read_text(encoding='utf-8-sig'))
    native = read('result.json')
    wsl = read('wsl-result.json')
    samples = wsl['semantic_samples']
    assert [row['stage'] for row in samples] == ['old', 'same', 'successor']
    identities = [native[key] for key in ('old', 'same_version', 'successor')]
    for sample, identity in zip(samples, identities):
        assert sample['pid'] == identity['pid'] and sample['instance_id'] == identity['instance_id']
        check_renders(sample['glimpse'], sample['dock'])
        assert sample['parse']['qualnames'] == QUALNAMES
        assert sample['parse']['source_sha256'] == hashlib.sha256(SOURCE.encode()).hexdigest()
    assert len({row['oracle']['glimpse']['sha256'] for row in samples}) == 1
    assert len({row['oracle']['dock']['sha256'] for row in samples}) == 1
    old = identities[0]['pid']
    body = read(f'semantic-body-completed-{old}.json')
    finalizer = read(f'semantic-finalizer-entered-{old}.json')
    delivery = read(f'semantic-delivery-completed-{old}.json')
    finished = read(f'semantic-finalizer-completed-{old}.json')
    held = wsl['semantic_finalizer_hold']
    assert held['identity']['pid'] == old and held['identity']['phase'] == 'draining'
    assert held['identity']['instance_id'] == identities[0]['instance_id']
    assert body['qpc'] <= finalizer['qpc'] <= held['response_qpc'] < delivery['qpc'] <= finished['qpc']
    assert check_renders(body['renders']['glimpse'], body['renders']['dock']) == body['renders']['oracle']
    assert body['parse']['qualnames'] == QUALNAMES
    source = body['policy']['sources']['fixture.semantic']
    assert source['body']['seen'] == source['body']['emitted'] == 1
    assert source['success']['seen'] == source['success']['cut'] == 1 and source['success']['emitted'] == 0
    delivered = (lane / 'semantic-delivery.json').read_bytes()
    assert len(delivered) == delivery['bytes'] and hashlib.sha256(delivered).hexdigest() == delivery['sha256']
    exits = [json.loads(line) for line in (lane / 'actual-interpreter-exits.jsonl').read_text().splitlines()]
    assert len(exits) == 3
    old_exit = next(row for row in exits if row['pid'] == old)
    assert finished['wall_time_ns'] // 100 + 116444736000000000 < old_exit['exit_filetime']
    assert (lane / 'job-completed').exists()
    assert json.loads(delivered)['parse']['source_sha256'] == hashlib.sha256(SOURCE.encode()).hexdigest()
    cold = wsl['cold']
    gc_rows = cold['metrics']['startup_gc']
    assert len(gc_rows) == 1
    start_qpc = cold['native_start']['qpc'] / cold['native_start']['frequency']
    assert start_qpc < gc_rows[0]['started_qpc'] <= gc_rows[0]['completed_qpc']
    assert gc_rows[0]['duration_s'] == gc_rows[0]['completed_qpc'] - gc_rows[0]['started_qpc']
    assert gc_rows[0]['completed_qpc'] <= cold['metrics']['tagged_post_replies'][0]['monotonic']
    assert all(row['owner'] == 'workflowy_mcp.broker_protocol.gc_logs' for row in gc_rows)
    for successor in wsl['successors']:
        metrics = successor['metrics']
        assert len(metrics['startup_gc']) == 1 and len(metrics['refreshes']) == 1
        refresh = metrics['refreshes'][0]
        # RefreshOutcome.to_result_dict preserves the legacy success shape;
        # it does not export RefreshOutcome.status. The observer's None is not
        # a failed refresh. Require the returned full-size count and the whole
        # unchanged completion/counter line below, not an invented status key.
        assert refresh['node_count'] >= 50000
        assert refresh['completed_qpc'] >= refresh['started_qpc']
        assert refresh['duration_s'] == refresh['completed_qpc'] - refresh['started_qpc']
    totals = []
    for identity in identities:
        pid = identity['pid']
        exit_row = next(row for row in exits if row['pid'] == pid)
        assert exit_row['exited'] and exit_row['exit_code'] == 0 and exit_row['process_handle_observation']
        assert exit_row['post_exit_delete_sharing_released'] and exit_row['creation_filetime']
        early, tail = read(f'semantic-early-{pid}.json'), read(f'semantic-late-{pid}.json')
        assert early['pid'] == tail['pid'] == pid and not early['server_imported'] and not early['output_imported']
        assert tail['managed_retired'] and not tail['worker_alive']
        no_console(early)
        no_console(tail)
        channels = early['channels']
        assert channels['stdout']['handle'] != channels['stderr']['handle']
        assert channels['stdout']['file_id_hex'] == channels['stderr']['file_id_hex']
        assert early['read_lifetime_handles'] and early['delete_file_error'] == 32
        for channel in channels.values():
            assert channel['granted_access'] & 4 and not channel['granted_access'] & 2
            assert channel['path'].endswith(f'workflowy-mcp-server-{pid}.log')
        data = (lane / 'logs' / f'workflowy-mcp-server-{pid}.log').read_bytes()
        refresh_lines = [part + b'\n' for part in data.split(b'\n')[:-1]
                         if b'Refreshed /nodes-export cache (' in part]
        final_metrics = read(f'native-final-{pid}.json')
        completed_refreshes = [row for row in final_metrics['refreshes'] if row.get('node_count') is not None]
        assert len(refresh_lines) == len(completed_refreshes)
        for line, measured in zip(refresh_lines, completed_refreshes):
            assert measured['node_count'] >= 50000
            assert f'{measured["node_count"]} nodes, base '.encode() in line
            assert b' index[' in line and line.endswith(b']\n')
        rows = []
        for label, marker, expected in [('early', EARLY, 1), ('late', LATE, 1),
                ('body', BODY, int(pid == old)), ('finalizer', FINALIZER, int(pid == old)),
                ('delivery', DELIVERY, int(pid == old)), ('managed', b'U02-SEMANTIC-MANAGED', int(pid == old)),
                ('silent', b'U02-SEMANTIC-SILENT', 0)]:
            actual = data.count(marker)
            assert actual == expected, (pid, label, expected, actual)
            rows.append({'route': label, 'hex': marker.hex(), 'bytes_per_occurrence': len(marker),
                         'lfs_per_occurrence': marker.count(b'\n'), 'expected': expected, 'actual': actual,
                         'matched_sha256': hashlib.sha256(marker * actual).hexdigest()})
        if pid == old:
            assert data.index(BODY) < data.index(FINALIZER) < data.index(DELIVERY) < data.index(LATE)
        totals.append({'pid': pid, 'bytes': len(data), 'physical_lfs': data.count(b'\n'),
                       'sha256': hashlib.sha256(data).hexdigest(), 'markers': rows,
                       'complete_refresh_lines': [{'hex': line.hex(), 'bytes': len(line), 'physical_lfs': 1,
                           'sha256': hashlib.sha256(line).hexdigest()} for line in refresh_lines]})
    for record in (read(f'semantic-body-entered-{old}.json'), finalizer, finished):
        assert record['lifecycle']['phase'] == 'draining'
        no_console(record)
    return {'files': totals, 'accepted_body': body, 'held_finalizer': held, 'delivery': delivery,
            'startup_gc': gc_rows, 'successor_phases': [row['metrics'] for row in wsl['successors']],
            'semantic_samples': samples, 'limits': 'Private config and saved data; parse/render work, not a mutating map job, installed release or continuous whole descendant census.'}
