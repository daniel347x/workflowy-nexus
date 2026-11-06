"""TEST ONLY: unchanged requested-GUI action against a private GUI-subsystem stub."""
from __future__ import annotations

import asyncio
import hashlib
import json
import os
from pathlib import Path
import struct
import sys
import time

from windows_launch_exit_fixture import await_file, write_json


def pe_subsystem(path):
    data = Path(path).read_bytes()
    pe = struct.unpack_from('<I', data, 0x3c)[0]
    assert data[:2] == b'MZ' and data[pe:pe + 4] == b'PE\0\0'
    return struct.unpack_from('<H', data, pe + 24 + 68)[0]


# @beacon[
#   id=windows-launch-gui@install,
#   role=install: deferred real requested-GUI call,
#   slice_labels=nexus-loading-flow,mci-harness,
#   kind=ast,
#   comment=Calls the unchanged WindSurf owner with configured-first private GUI-subsystem candidates and original group and DEVNULL semantics; records canonical and guard identities for independent child exclusion without touching the handler editor or launch flags.,
# ]
def install():
    if os.environ.get('D2_EXIT_MODE') != 'gui' or 'http' not in sys.argv or getattr(install, '_done', False):
        return
    install._done = True
    import windows_fixture_hooks
    configure = windows_fixture_hooks.configure

    def configured(server, lane):
        configure(server, lane)

        @server.mcp.tool(name='d2_requested_gui')
        async def launch(goto: bool) -> dict:
            import msvcrt
            from workflowy_mcp import server_bootstrap
            from windows_launch_file_fixture import file_identity, native_api
            from windows_output_qualification import file_graph
            from windows_fixture_runtime import native_console_placement
            executable = os.environ['D2_GUI_EXE']
            assert server.get_windsurf_exe_candidates()[0] == executable
            assert pe_subsystem(executable) == 2
            label = 'goto' if goto else 'reuse'
            os.environ['D2_GUI_LABEL'] = label
            path = str(lane / 'requested-target.md')
            server._launch_windsurf(path, 7 if goto else None)
            guard = msvcrt.get_osfhandle(server_bootstrap._writer_guard.handle.fileno())
            return {'pid': os.getpid(), 'label': label, 'executable': executable,
                'target_path': path, 'expected_args': ['-g', path + ':7'] if goto else ['-r', path],
                'subsystem': 2, 'file_graph': file_graph(), 'guard': file_identity(native_api(), guard),
                'placement': native_console_placement()}

    windows_fixture_hooks.configure = configured


# @beacon[
#   id=windows-launch-gui@driver,
#   role=driver: requested-GUI child and real daemon custody,
#   slice_labels=nexus-loading-flow,mci-harness,
#   kind=ast,
#   comment=Runs both real requested-GUI argument forms and waits for a contained all-window sample while each stub remains alive; retains child birth/image and actual exit handles then drains the daemon naturally, separate from file-byte and no-console observations.,
# ]
def driver():
    from workflowy_mcp.daemon_launch import launch_daemon
    from windows_launch_graph_fixture import api, control, identity, tool_result, wait_exit, wait_ready
    from fastmcp import Client
    from fastmcp.client.transports import StreamableHttpTransport
    root = Path(os.environ['D2_EXIT_CASE_ROOT'])
    daemon = launch_daemon(sys._base_executable, sys.executable,
        [sys.executable, '-m', 'workflowy_mcp', '--transport', 'http'], env=dict(os.environ))
    children = []
    try:
        ready = wait_ready()
        assert ready['pid'] == daemon.pid

        async def calls():
            url = f"http://127.0.0.1:{os.environ['WORKFLOWY_MCP_HTTP_PORT']}/mcp"
            async with Client(StreamableHttpTransport(url, headers={'Authorization': 'Bearer d2-native-fixture-bearer'})) as client:
                result = []
                for goto in (True, False):
                    reply = await client.call_tool('d2_requested_gui', {'goto': goto})
                    assert not reply.is_error, reply
                    result.append(tool_result(reply))
                return result

        replies = asyncio.run(calls())
        for label in ('goto', 'reuse'):
            await_file(root / ('gui-' + label + '.json'))
            row = json.loads((root / ('gui-' + label + '.json')).read_text(encoding='utf-8-sig'))
            recorded = row['identity']
            handle = api().OpenProcess(0x101000, False, recorded['pid'])
            assert handle
            live = identity(handle, recorded['pid'])
            assert live['creation_filetime'] == recorded['creation_filetime']
            assert live['executable'].casefold() == recorded['executable'].casefold()
            assert api().WaitForSingleObject(handle, 0) == 258
            children.append((label, handle, live))
        (root / 'gui-sample-request').write_text('both requested GUI stubs alive under exact handles')
        await_file(root / 'gui-windows-sample.json')
        for label, handle, live in children:
            (root / ('gui-release-' + label)).write_text('contained window and handle evidence retained')
            assert wait_exit(handle) == 0
        control('POST', {'protocol': 1, 'expected_instance_id': ready['instance_id']})
        assert wait_exit(daemon._process) == 0
        write_json(root / 'gui-outcome.json', {'daemon_pid': daemon.pid, 'daemon_actual_handle': daemon._process,
            'daemon_exit': 0, 'replies': replies, 'children': [{'label': label, 'actual_handle': handle,
                'exit_code': 0, 'identity': live} for label, handle, live in children],
            'qpc': time.perf_counter(), 'identity_kind': 'private-source-overlay-not-installed-revision'})
    finally:
        daemon.close()
        for _, handle, _ in children:
            api().CloseHandle(handle)


def verify_gui(root):
    from windows_launch_graph_fixture import no_console_oracle
    out = json.loads((root / 'gui-outcome.json').read_text())
    result = json.loads((root / 'result.json').read_text(encoding='utf-8-sig'))
    windows = json.loads((root / 'gui-windows-sample.json').read_text(encoding='utf-8-sig'))
    assert out['daemon_exit'] == 0 and out['daemon_actual_handle']
    assert len(out['children']) == len(out['replies']) == 2
    children = []
    for child, reply in zip(out['children'], out['replies']):
        assert child['actual_handle'] and child['exit_code'] == 0
        row = json.loads((root / ('gui-' + child['label'] + '.json')).read_text(encoding='utf-8-sig'))
        data = reply['structured_content']
        assert row['args'] == data['expected_args'] and data['subsystem'] == 2
        assert row['identity']['creation_filetime'] == child['identity']['creation_filetime']
        assert row['identity']['executable'].casefold() == data['executable'].casefold()
        assert row['identity']['station'] == data['placement']['station']
        assert row['identity']['desktop'] == data['placement']['desktop']
        assert not row['identity']['uoi_flags'] & 1
        no_console_oracle({'console_oracles': {**row, 'no_console': True}})
        no_console_oracle(data['placement'])
        assert row['window'] and row['window_owner'] == child['identity']['pid']
        assert row['requested_gui']
        # The native full handle table is retained, not only standard slots.
        assert all(item['file_id'] for item in row['handles'] if item['file_type'] == 1)
        ids = {item['file_id'] for item in row['handles'] if item['file_id']}
        assert data['file_graph']['channels']['stdout']['file_id_hex'] not in ids
        assert data['guard']['file_id_hex'] not in ids
        assert any(item['pid'] == child['identity']['pid'] and item['hwnd'] == row['window'] for item in windows['windows'])
        children.append({'label': child['label'], 'identity': child['identity'], 'args': row['args'],
            'file_ids': sorted(ids), 'requested_window': row['window'], 'window_visible': row['window_visible'], 'no_console': True})
    pid = out['daemon_pid']
    target = next(row for row in result['targets'] if row['pid'] == pid)
    assert target['actual_handle_observation'] and target['exit_code'] == 0 and target['post_exit_file_released']
    early = json.loads((root / f'target-{pid}.ready.json').read_text())
    late = json.loads((root / f'late-{pid}.json').read_text())
    no_console_oracle(early); no_console_oracle(late)
    assert late['entered'] and late['managed_retired']
    raw = (root / f'canonical-{pid}.bin').read_bytes()
    markers = [f'U02-EXIT-FIRST-OUT:{pid}\n'.encode(), f'U02-EXIT-FIRST-ERR:{pid}\n'.encode(), f'U02-EXIT-LATE:{pid}\n'.encode()]
    assert all(raw.count(marker) == 1 for marker in markers)
    assert raw.count(b'Launched WindSurf for ') == 2
    return {'daemon_pid': pid, 'bytes': len(raw), 'physical_lfs': raw.count(b'\n'),
        'sha256': hashlib.sha256(raw).hexdigest(), 'markers': [{'hex': marker.hex(), 'expected': 1,
            'actual': raw.count(marker), 'bytes': len(marker), 'lfs': marker.count(b'\n'),
            'sha256': hashlib.sha256(marker).hexdigest()} for marker in markers],
        'launch_diagnostic_expected': 2, 'launch_diagnostic_actual': raw.count(b'Launched WindSurf for '), 'children': children}
