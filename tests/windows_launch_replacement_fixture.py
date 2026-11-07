"""TEST ONLY: actual native shim negotiation and own-venv replacement.

The two private overlays have separately pinned source identities, not installed
release provenance. Product shim, lifecycle, identity and launch code are intact.
The only shim wrappers observe returned values; the existing inert upstream and
accepted-child fixtures are explicit, not semantic Cartographer qualification.
"""
from __future__ import annotations

import asyncio
from dataclasses import asdict
import hashlib
import json
import os
from pathlib import Path
import sys
import threading
import time

from windows_launch_exit_fixture import await_file, write_json


def event(name, **values):
    root = Path(os.environ['D2_EXIT_CASE_ROOT'])
    write_json(root / f'replacement-{name}-{os.getpid()}.json', {
        'pid': os.getpid(), 'qpc': time.perf_counter(), **values})


# @beacon[
#   id=windows-launch-replacement@install,
#   role=install: deferred identity work and native shim observations,
#   slice_labels=nexus-loading-flow,mci-harness,
#   kind=ast,
#   comment=Observes the real shim's identity comparison control replies and own launch without changing their results; deferred fixture tools retain accepted body child finalizer delivery and refresh ordering on separate pinned private overlays rather than claiming an installed release.,
# ]
def install():
    """Observe real results and extend only the existing deferred inert fixture."""
    if os.environ.get('D2_EXIT_MODE') != 'replacement' or getattr(install, '_done', False):
        return
    install._done = True
    if 'http' not in sys.argv:
        from workflowy_mcp.shim import AttachState
        observe = AttachState.observe
        control = AttachState.control

        def observed(self, peer):
            value = observe(self, peer)
            event('observe-' + str(getattr(observed, 'sequence', 0)), local=asdict(self.local),
                peer=peer, relation=self.relation, replacement_capable=self.replacement_capable,
                executable=sys.executable, prefix=sys.prefix)
            observed.sequence = getattr(observed, 'sequence', 0) + 1
            return value

        async def controlled(self, method, **kwargs):
            value = await control(self, method, **kwargs)
            event('control-' + str(getattr(controlled, 'sequence', 0)), method=method,
                request=kwargs, response=value)
            controlled.sequence = getattr(controlled, 'sequence', 0) + 1
            return value

        AttachState.observe, AttachState.control = observed, controlled
        return
    import windows_fixture_hooks
    configure = windows_fixture_hooks.configure

    def configured(server, lane):
        configure(server, lane)
        from workflowy_mcp.daemon_identity import installed_identity
        from windows_fixture_runtime import native_console_placement
        from windows_output_qualification import file_graph
        refresh = server.WorkFlowyClient.refresh_nodes_export_cache

        async def refreshed(self, **kwargs):
            event('refresh-enter')
            value = await refresh(self, **kwargs)
            event('refresh-complete', returned=value)
            return value

        server.WorkFlowyClient.refresh_nodes_export_cache = refreshed

        @server.mcp.tool(name='d2_replacement_identity')
        async def identity_tool() -> dict:
            from workflowy_mcp.daemon_output import current_output_owner
            owner = current_output_owner()
            return {'pid': os.getpid(), 'identity': asdict(installed_identity()),
                'executable': sys.executable, 'prefix': sys.prefix, 'package_file': server.__file__,
                'placement': native_console_placement(), 'file_graph': file_graph(),
                'managed_path': owner.path}

        @server.mcp.tool(name='d2_replacement_work')
        async def work() -> dict:
            ctl = server.daemon_lifecycle.active_lifecycle()

            async def accepted():
                event('body-start')
                try:
                    while not (lane / 'replacement-release-body').exists():
                        if ctl.snapshot()['phase'] == 'draining':
                            event('body-draining')
                        await asyncio.sleep(.02)
                    event('body-complete')
                finally:
                    event('finalizer-enter')
                    while not (lane / 'replacement-release-finalizer').exists():
                        await asyncio.sleep(.02)
                    payload = b'U02-REPLACEMENT-ACCEPTED-DELIVERY\n'
                    (lane / 'replacement-delivery.bin').write_bytes(payload)
                    event('delivery', bytes=len(payload), sha256=hashlib.sha256(payload).hexdigest())
                    os.write(2, b'U02-REPLACEMENT-FINALIZER\n')
                    event('finalizer-complete')

            child = ctl.spawn_admitted_child('U02-replacement-accepted-work', accepted())
            ctl.track_background_task(child, 'U02-replacement-accepted-work')
            return {'accepted': True, 'pid': os.getpid()}

    windows_fixture_hooks.configure = configured


async def call_tools(*names):
    from fastmcp import Client
    from fastmcp.client.transports import StreamableHttpTransport
    from windows_launch_graph_fixture import tool_result
    url = f"http://127.0.0.1:{os.environ['WORKFLOWY_MCP_HTTP_PORT']}/mcp"
    async with Client(StreamableHttpTransport(url, headers={'Authorization': 'Bearer d2-native-fixture-bearer'})) as client:
        values = []
        for name in names:
            value = await client.call_tool(name, {})
            assert not value.is_error, value
            values.append(tool_result(value))
        return values


def protocol(python):
    """Use the existing native stdio client and unchanged actual shim entry."""
    from windows_launch_exit_fixture import shim_driver
    assert sys.executable.casefold() == python.casefold()
    shim_driver(retry_not_sent=True)


def exited_identity(handle, recorded):
    """Join retained-handle FILETIMEs to the already observed live image/birth."""
    import ctypes
    from windows_launch_graph_fixture import api
    times = [ctypes.c_uint64() for _ in range(4)]
    assert api().GetProcessTimes(handle, *(ctypes.byref(value) for value in times))
    assert times[0].value == recorded['creation_filetime']
    assert times[1].value > times[0].value
    return {**recorded, 'exit_filetime': times[1].value}


# @beacon[
#   id=windows-launch-replacement@driver,
#   role=driver: actual own-venv shim replacement and whole fixture work,
#   slice_labels=nexus-loading-flow,mci-harness,
#   kind=ast,
#   comment=Seeds an older private daemon with the real binding then drives the unchanged native stdio shim from its newer own venv while selection remains old; holds accepted child and finalizer through drain and records actual old and successor handles natural exits exact identity file release and independent console facts.,
# ]
def driver():
    from workflowy_mcp.daemon_launch import launch_daemon
    from windows_launch_graph_fixture import api, control, identity, target_record, wait_exit, wait_ready
    root = Path(os.environ['D2_EXIT_CASE_ROOT'])
    old_python = os.environ['D2_REPLACEMENT_OLD_PYTHON']
    old = launch_daemon(sys._base_executable, old_python,
        [old_python, '-m', 'workflowy_mcp', '--transport', 'http'], env=dict(os.environ))
    successor_handle = None
    errors = []

    def invoke_shim():
        try:
            protocol(sys.executable)
        except BaseException as error:
            errors.append(repr(error))

    try:
        old_ready = wait_ready()
        assert old_ready['pid'] == old.pid
        old_live = identity(old._process, old.pid)
        initial = asyncio.run(call_tools('d2_replacement_identity', 'd2_replacement_work'))
        await_file(root / f'replacement-body-start-{old.pid}.json')
        worker = threading.Thread(target=invoke_shim, name='fixture-native-shim-client')
        worker.start()
        await_file(root / f'replacement-body-draining-{old.pid}.json')
        assert old.poll() is None and not (root / 'protocol-result.json').exists()
        event('body-held', old_pid=old.pid, old_alive=True, protocol_unreturned=True)
        (root / 'replacement-release-body').write_text('drain observed; finish accepted body')
        await_file(root / f'replacement-finalizer-enter-{old.pid}.json')
        assert old.poll() is None and not (root / 'protocol-result.json').exists()
        event('finalizer-held', old_pid=old.pid, old_alive=True, protocol_unreturned=True)
        (root / 'replacement-release-finalizer').write_text('finalizer witness retained; finish delivery')
        assert wait_exit(old._process) == 0
        old_exited = exited_identity(old._process, old_live)
        event('old-exit', old=old_exited, actual_handle=old._process, exit_code=0)
        worker.join(timeout=120)
        assert not worker.is_alive() and not errors, errors
        ready = wait_ready()
        assert ready['pid'] != old.pid and ready['instance_id'] != old_ready['instance_id']
        successor = target_record(ready['pid'])
        successor_handle = api().OpenProcess(0x101000, False, ready['pid'])
        assert successor_handle
        new_live = identity(successor_handle, ready['pid'])
        assert new_live['creation_filetime'] == successor['creation_filetime']
        current = asyncio.run(call_tools('d2_replacement_identity'))[0]
        selected = json.loads(Path(os.environ['D2_REPLACEMENT_SELECTION']).read_text(encoding='utf-8-sig'))
        request = control('POST', {'protocol': 1, 'expected_instance_id': ready['instance_id']})
        assert wait_exit(successor_handle) == 0
        new_exited = exited_identity(successor_handle, new_live)
        write_json(root / 'replacement-outcome.json', {'old_snapshot': old_ready, 'new_snapshot': ready,
            'old_identity_tool': initial[0], 'work_reply': initial[1], 'new_identity_tool': current,
            'selection_after': selected, 'old_exit': 0, 'new_exit': 0,
            'old_actual_handle': old._process, 'new_actual_handle': successor_handle,
            'old_process': old_exited, 'new_process': new_exited,
            'final_drain': request, 'identity_kind': 'private-source-overlay-not-installed-revision'})
    finally:
        old.close()
        if successor_handle:
            api().CloseHandle(successor_handle)


# @beacon[
#   id=windows-launch-replacement@verify,
#   role=verify_replacement: independent saved native replacement oracle,
#   slice_labels=nexus-loading-flow,mci-harness,
#   kind=ast,
#   comment=Checks actual identities own-venv and stale-selection separation accepted-work ordering natural interpreter exits and file and console oracles independently; records exact canonical bytes physical LFs hashes and marker occurrences without installed-revision or real WSL claims.,
# ]
def verify_replacement(root):
    from windows_launch_graph_fixture import no_console_oracle
    out = json.loads((root / 'replacement-outcome.json').read_text())
    result = json.loads((root / 'result.json').read_text(encoding='utf-8-sig'))
    pins = json.loads((root / 'replacement-inputs.json').read_text(encoding='utf-8-sig'))
    old, new = out['old_snapshot'], out['new_snapshot']
    assert out['old_exit'] == out['new_exit'] == 0
    assert old['pid'] != new['pid'] and old['instance_id'] != new['instance_id']
    assert old['daemon']['commit'] == pins['old_commit']
    assert new['daemon']['commit'] == pins['new_commit']
    assert out['selection_after']['commit'] == pins['old_commit']
    assert out['old_actual_handle'] and out['new_actual_handle']
    assert out['new_process']['creation_filetime'] >= out['old_process']['exit_filetime']
    first = out['old_identity_tool']['structured_content']
    second = out['new_identity_tool']['structured_content']
    assert first['prefix'].casefold() == pins['old_venv'].casefold()
    assert second['prefix'].casefold() == pins['new_venv'].casefold()
    assert first['package_file'].casefold().startswith(pins['old_overlay'].casefold() + '\\')
    assert second['package_file'].casefold().startswith(pins['new_overlay'].casefold() + '\\')
    observed = [json.loads(path.read_text()) for path in root.glob('replacement-observe-*.json')]
    assert any(row['relation'] == 'local_newer' and row['replacement_capable'] and
        row['local']['commit'] == pins['new_commit'] and row['peer']['commit'] == pins['old_commit'] for row in observed)
    requests = [json.loads(path.read_text()) for path in root.glob('replacement-control-*.json')]
    assert any(row['method'] == 'POST' and row['request']['body']['expected_instance_id'] == old['instance_id'] and
        row['request']['body']['target_identity']['commit'] == pins['new_commit'] for row in requests)
    events = {name: json.loads((root / f'replacement-{name}-{old["pid"]}.json').read_text())
        for name in ('body-start', 'body-draining', 'body-complete', 'finalizer-enter', 'delivery', 'finalizer-complete')}
    assert [events[name]['qpc'] for name in events] == sorted(events[name]['qpc'] for name in events)
    assert any(json.loads(path.read_text())['old_alive'] for path in root.glob('replacement-body-held-*.json'))
    assert any(json.loads(path.read_text())['old_alive'] for path in root.glob('replacement-finalizer-held-*.json'))
    delivery = (root / 'replacement-delivery.bin').read_bytes()
    assert delivery == b'U02-REPLACEMENT-ACCEPTED-DELIVERY\n'
    assert hashlib.sha256(delivery).hexdigest() == events['delivery']['sha256']
    refresh = json.loads((root / f'replacement-refresh-complete-{new["pid"]}.json').read_text())
    assert refresh['qpc'] > events['finalizer-complete']['qpc']
    rows = []
    for pid in (old['pid'], new['pid']):
        target = next(row for row in result['targets'] if row['pid'] == pid)
        assert target['exit_code'] == 0 and target['actual_handle_observation'] and target['post_exit_file_released']
        early = json.loads((root / f'target-{pid}.ready.json').read_text())
        late = json.loads((root / f'late-{pid}.json').read_text())
        no_console_oracle(early); no_console_oracle(late)
        no_console_oracle(first['placement'] if pid == old['pid'] else second['placement'])
        assert late['entered'] and late['managed_retired']
        assert not early['server_imported'] and not early['output_imported']
        assert early['channels']['stdout']['file_id_hex'] == early['channels']['stderr']['file_id_hex']
        assert early['read_lifetime_handles'] and early['delete_file_error'] == 32
        data = (root / f'canonical-{pid}.bin').read_bytes()
        markers = [f'U02-EXIT-FIRST-OUT:{pid}\n'.encode(), f'U02-EXIT-FIRST-ERR:{pid}\n'.encode(), f'U02-EXIT-LATE:{pid}\n'.encode()]
        if pid == old['pid']:
            markers.append(b'U02-REPLACEMENT-FINALIZER\n')
        marker_rows = []
        for marker in markers:
            assert data.count(marker) == 1
            marker_rows.append({'hex': marker.hex(), 'bytes': len(marker), 'lfs': marker.count(b'\n'),
                'sha256': hashlib.sha256(marker).hexdigest(), 'expected': 1, 'actual': data.count(marker)})
        rows.append({'pid': pid, 'bytes': len(data), 'lfs': data.count(b'\n'),
            'sha256': hashlib.sha256(data).hexdigest(), 'markers': marker_rows})
    protocol_row = json.loads((root / 'protocol-result.json').read_text())
    stdout = (root / 'shim.stdout.bin').read_bytes()
    from windows_launch_exit_fixture import is_not_sent_restarting
    assert protocol_row['shim_exit_code'] == 0 and protocol_row['messages'] == 2 + len(protocol_row['ping_replies'])
    assert all(is_not_sent_restarting(reply) for reply in protocol_row['ping_replies'][:-1])
    assert not protocol_row['ping_replies'][-1]['result'].get('isError')
    assert len(stdout) == protocol_row['stdout_bytes'] and hashlib.sha256(stdout).hexdigest() == protocol_row['stdout_sha256']
    assert all(json.loads(line)['jsonrpc'] == '2.0' for line in stdout.splitlines())
    return {'canonical_files': rows, 'old_pid': old['pid'], 'new_pid': new['pid'],
        'identity_kind': out['identity_kind'], 'accepted_fixture_delivery': events['delivery'],
        'protocol': protocol_row}
