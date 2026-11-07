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
