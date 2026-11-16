"""Portable saved-record sensitivity beside contained, observed native bindings."""
import json
import ast
import os
from pathlib import Path
import shutil
import subprocess
from uuid import uuid4

import pytest

from windows_launch_file_fixture import (OBJECT_NAMES, OBJECT_PROBE_ARGUMENTS, OBJECT_PROBE_ENVIRONMENT,
    SCENARIOS, OUT, ERR, MANAGED, LATE, OLD, verify_file_cases, verify_fault_cases, verify_launch_fault_cases,
    verify_public_object_case, verify_public_witness)


def test_native_child_bootstrap_keeps_own_support_importable_in_isolated_mode():
    """Execute the real entry branch with a model child, not a Windows process."""
    from types import SimpleNamespace
    path = Path(__file__).with_name('windows_launch_file_fixture.py')
    source = ast.parse(path.read_text())
    entry = source.body[-1]
    isolated = SimpleNamespace(argv=[str(path), 'child'], path=[])
    observed = []

    def child():
        assert isolated.path == [str(path.parent)]
        observed.append('own fixture directory installed before child imports')

    namespace = {'__name__': '__main__', '__file__': str(path), 'sys': isolated, 'Path': Path, 'child': child}
    exec(compile(ast.Module(body=[entry], type_ignores=[]), str(path), 'exec'), namespace)
    assert observed


def synthetic_files(root, scenarios=SCENARIOS):
    """Model data only. These records do not claim an actual Windows launch."""
    oracle = {'no_console': True, 'get_console_process_list_count': 0, 'get_console_process_list_error': 6,
        'fresh_conout_opened': False, 'fresh_conout_error': 6}
    rows = []
    for binding in ('python', 'powershell'):
        for scenario in scenarios:
            case = root / (binding + '-' + scenario)
            case.mkdir()
            pid = 100 + len(rows)
            path = None if scenario in {'open', 'acl'} else str(case / 'logs' / (
                f'workflowy-mcp-server-{pid}.log' if scenario in {'normal', 'collision', 'lifetime', 'objects'} else 'workflowy-mcp-server-pending-nonce.log.tmp'))
            channels = {'stdout': {'handle': 10, 'granted_access': 4, 'file_id_hex': 'target'},
                'stderr': {'handle': 11, 'granted_access': 4, 'file_id_hex': 'target'}}
            early = {'pid': pid, 'executable': 'C:\\own\\Scripts\\python.exe', 'console_oracles': oracle,
                'uoi_flags': 0, 'server_imported': False, 'regular_file': scenario not in {'open', 'acl'}, 'channels': channels,
                'read_lifetime_handles': [] if scenario == 'lifetime' else [12], 'delete_file_error': 32,
                'std_file_types': {'stdout': 2, 'stderr': 2}}
            suspended = {'pid': pid, 'creation_filetime': pid * 1000, 'image': 'C:\\allowed\\python.exe',
                'before_resume': True, 'user_cpu_100ns': 0, 'child_venv_hook': ['__PYVENV_LAUNCHER__=' + early['executable']],
                'std_slots': {'stdin': 9, 'stdout': 10, 'stderr': 11},
                'handles': [{'handle': handle, 'granted_access': access, 'file_id_hex': 'target', 'handle_attributes': attributes}
                    for handle, access, attributes in ((10, 4, 2), (11, 4, 2), (12, 1, 0))]}
            created = json.loads(json.dumps(suspended))
            for item in created['handles']:
                item['path'] = 'C:\\owned\\workflowy-mcp-server-pending-nonce.log.tmp'
            for name, value in (('target.ready.json', early), ('suspended.json', suspended), ('created-snapshot.json', created),
                ('running.json', {'console_oracles': oracle, 'child_pid': pid + 1000,
                    'path': None if scenario in {'open', 'acl'} else path,
                    'capture_errors': ['no file'] if scenario in {'open', 'acl'} else []}),
                ('late.json', {'console_oracles': oracle, 'entered': True, 'managed_retired': True, 'worker_alive': False}),
                ('child.json', {'pid': pid + 1000, 'parent_pid': pid, 'console_oracles': oracle, 'file_ids': []})):
                (case / name).write_text(json.dumps(value))
            if path:
                (case / 'canonical.bin').write_bytes(OUT + ERR + MANAGED + LATE)
            if scenario in {'collision', 'locked-collision'}:
                (case / 'logs').mkdir()
                old = f'workflowy-mcp-server-{pid}.closed-stamp-nonce.log' if scenario == 'collision' else f'workflowy-mcp-server-{pid}.log'
                (case / 'logs' / old).write_bytes(OLD)
            if scenario == 'acl':
                (case / 'acl-evidence.json').write_text(json.dumps({'binding': binding, 'winerror': 5,
                    'original_sddl': 'D:AI', 'restored_sddl_equal': True,
                    'restored': True, 'backup_sha256': 'a' * 64}))
            rows.append({'binding': binding, 'scenario': scenario, 'pid': pid, 'creation_filetime': pid * 1000,
                'image': suspended['image'], 'path': path, 'exit_code': 0, 'actual_handle_observation': True,
                'parent_std_unchanged': True, 'parent_hook_before': None, 'parent_hook_after': None,
                'sentinel_ids': ['parent-out', 'parent-err', 'extra'], 'post_exit_file_released': path is not None,
                'logging_error': None if scenario in {'normal', 'collision', 'objects'} else 'real owned file fault',
                'observation_kind': 'synthetic model, not native evidence'})
    (root / 'file-results.json').write_text(json.dumps(rows))
    (root / 'binding-observation-parity.json').write_text(json.dumps({'reconstructed_exact': True,
        'observation_calls': 4, 'product_flags_unchanged': True, 'product_api_calls_unchanged': True}))


def synthetic_objects(root):
    """Model only: positive parent, two suspended checkpoints and a running child."""
    import hashlib
    import subprocess
    synthetic_files(root, ('objects',))
    rows = json.loads((root / 'file-results.json').read_text())
    names = list(OBJECT_NAMES)
    for row in rows:
        case = root / (row['binding'] + '-objects')
        parent = {'pid': 20, 'creation_filetime': 200, 'executable': 'parent.exe'}
        expected = {'argv': ['venv.exe', '-m', 'windows_launch_file_fixture', *OBJECT_PROBE_ARGUMENTS],
            'cwd': 'C:\\owned', 'environment': {'__PYVENV_LAUNCHER__': 'C:\\own\\Scripts\\python.exe',
                **OBJECT_PROBE_ENVIRONMENT}}
        (case / 'create-request.json').write_text(json.dumps(expected))
        (case / 'objects.json').write_text(json.dumps({'parent': parent, 'sentinels': dict.fromkeys(names, 30)}))
        (case / 'created.json').write_text(json.dumps({'primary_thread_handle': 500, 'primary_thread_id': 501, 'before_resume': True}))
        raw = ('\0'.join(key + '=' + value for key, value in expected['environment'].items()) + '\0\0').encode('utf-16-le')
        common = {'sentinel_types': dict.fromkeys(names, 10), 'errors': []}
        for snapshot_name, objects_name in [('created-snapshot.json', 'created-objects.json'), ('suspended.json', 'suspended-objects.json')]:
            path = case / snapshot_name;value = json.loads(path.read_text())
            value.update(environment_utf16_hex=raw.hex(), environment_sha256=hashlib.sha256(raw).hexdigest(),
                command=subprocess.list2cmdline(expected['argv']), cwd=expected['cwd'])
            path.write_text(json.dumps(value))
            (case / objects_name).write_text(json.dumps({'names': names, 'before_original_resume': True,
                'observation_kind': 'suspended-before-original-resume',
                'parent_positive': {**common, 'identity': parent, 'matches': dict.fromkeys(names, [30])},
                'target': {**common, 'identity': {'pid': row['pid'], 'creation_filetime': row['creation_filetime'],
                    'executable': row['image'], 'user_cpu_100ns': 0}, 'matches': dict.fromkeys(names, [])}}))
        child_identity = {'pid': row['pid'] + 1000, 'creation_filetime': (row['pid'] + 1000) * 1000,
            'executable': row['image'], 'user_cpu_100ns': 25}
        (case / 'child.json').write_text(json.dumps({'pid': child_identity['pid'], 'parent_pid': row['pid'],
            'creation_filetime': child_identity['creation_filetime'], 'executable': child_identity['executable'],
            'file_ids': [], 'console_oracles': {'no_console': True, 'get_console_process_list_count': 0,
                'get_console_process_list_error': 6, 'fresh_conout_opened': False, 'fresh_conout_error': 6}}))
        (case / 'child-objects.json').write_text(json.dumps({'names': names, 'before_original_resume': False,
            'observation_kind': 'running-child-before-release',
            'parent_positive': {**common, 'identity': parent, 'matches': dict.fromkeys(names, [30])},
            'target': {**common, 'identity': child_identity, 'matches': dict.fromkeys(names, [])}}))


@pytest.mark.parametrize('fault', [None, 'missing-parent-positive', 'inherited-event', 'inherited-pipe', 'inherited-section',
    'inherited-child-section', 'missing-child-positive', 'running-child-mislabeled', 'lost-object-class',
    'wrong-parent-birth', 'partial-scan', 'already-running', 'changed-environment', 'changed-empty-environment',
    'changed-empty-argument', 'environment-hash', 'changed-command', 'changed-cwd', 'lost-original-tid'])
def test_suspended_object_oracle_requires_positive_parent_and_complete_parameters(tmp_path, fault):
    synthetic_objects(tmp_path)
    case = tmp_path / 'python-objects'
    if fault in {'changed-environment', 'environment-hash', 'changed-command', 'changed-cwd'}:
        path = case / 'suspended.json';value = json.loads(path.read_text())
        if fault == 'changed-environment':
            import hashlib
            raw = bytes.fromhex(value['environment_utf16_hex']).replace('Ω'.encode('utf-16-le'), 'X'.encode('utf-16-le'))
            value['environment_utf16_hex'] = raw.hex();value['environment_sha256'] = hashlib.sha256(raw).hexdigest()
        elif fault == 'environment-hash': value['environment_sha256'] = 'wrong'
        elif fault == 'changed-command': value['command'] += ' additional work'
        else: value['cwd'] = 'C:\\foreign'
    elif fault in {'changed-empty-argument', 'changed-empty-environment'}:
        path = case / 'create-request.json';value = json.loads(path.read_text())
        if fault == 'changed-empty-argument':
            value['argv'][value['argv'].index('')] = 'no longer empty'
        else:
            value['environment']['D2_NATIVE_OBJECT_EMPTY'] = 'not empty'
    elif fault == 'lost-original-tid':
        path = case / 'created.json';value = json.loads(path.read_text());value['primary_thread_id'] = 0
    elif fault in {'inherited-child-section', 'missing-child-positive', 'running-child-mislabeled'}:
        path = case / 'child-objects.json';value = json.loads(path.read_text())
        if fault == 'inherited-child-section': value['target']['matches']['section'] = [99]
        elif fault == 'missing-child-positive': value['parent_positive']['matches']['job'] = []
        else: value['before_original_resume'] = True
    else:
        path = case / 'suspended-objects.json';value = json.loads(path.read_text())
        if fault == 'missing-parent-positive': value['parent_positive']['matches']['event'] = []
        elif fault in {'inherited-event', 'inherited-pipe', 'inherited-section'}:
            value['target']['matches'][{'inherited-event': 'event', 'inherited-pipe': 'pipe_write', 'inherited-section': 'section'}[fault]] = [99]
        elif fault == 'lost-object-class': value['names'].remove('job')
        elif fault == 'wrong-parent-birth': value['parent_positive']['identity']['creation_filetime'] += 1
        elif fault == 'partial-scan': value['target']['errors'] = [{'handle': 10, 'error': 6}]
        elif fault == 'already-running': value['target']['identity']['user_cpu_100ns'] = 1
    if fault:
        path.write_text(json.dumps(value))
        with pytest.raises(AssertionError):
            verify_file_cases(tmp_path, ('objects',))
    else:
        assert len(verify_file_cases(tmp_path, ('objects',))['cases']) == 2


def test_saved_suspended_object_evidence():
    """Verify an explicitly selected actual native record, never another native run."""
    source = os.environ.get('NEXUS_OBJECT_SAVED_RECORD')
    if not source:
        pytest.skip('explicit saved suspended-object native input required')
    verify_file_cases(Path(source), ('objects',))


def test_saved_native_acl_evidence():
    """Verify an explicitly selected actual ACL launch record, never another native run."""
    source = os.environ.get('NEXUS_ACL_SAVED_RECORD')
    if not source:
        pytest.skip('explicit saved native ACL input required')
    verify_file_cases(Path(source), ('acl',))


# @beacon[
#   id=windows-launch-file@native-acl-launch,
#   slice_labels=nexus-loading-flow,mci-harness,
#   kind=ast,
#   comment=Selects a real owned-directory ACL denial in both observed bindings; actual interpreter NUL fallback natural exits parameter and console witnesses plus restored ACL evidence remain separate from full-volume generic storage or installed-release proof.,
# ]
def test_windows_native_acl_launch_file_graph():
    from windows_fixture import run_controller, scratch_root, windows_path
    native, source = os.environ.get('NEXUS_RESTART_NATIVE_PYTHON'), os.environ.get('NEXUS_RESTART_SOURCE_ROOT')
    if not (native and source and shutil.which('pwsh.exe')):
        pytest.skip('explicit native Windows dependency/source inputs unavailable')
    scratch = scratch_root('NEXUS_RESTART_TEST_SCRATCH') / ('acl-launch-' + uuid4().hex)
    run_controller(Path(__file__).with_name('windows_launch_exit_contract.ps1'), scratch,
        ['-SourceRoot', source, '-NativePython', native, '-Scratch', windows_path(scratch),
         '-Mode', 'file', '-FileCases', 'acl'], budget=600)
    out = (scratch / 'controller.stdout.log').read_text(encoding='utf-8-sig', errors='replace')
    err = (scratch / 'controller.stderr.log').read_text(encoding='utf-8-sig', errors='replace')
    assert (scratch / 'exit-code.txt').read_text().strip() == '0', out + err + str(scratch)
    oracle = verify_file_cases(scratch, ('acl',))
    (scratch / 'independent-acl-oracle.json').write_text(json.dumps(oracle, indent=2))
    print(f'Actual owned-directory ACL launch evidence: {scratch}')


# @beacon[
#   id=windows-launch-file@native-suspended-objects,
#   slice_labels=nexus-loading-flow,mci-harness,
#   kind=ast,
#   comment=Selects the expanded object parameter and running-child graph in both observed current bindings; ten positive parent object classes created/pre-resume and child exclusions full Unicode empty and complex parameter bytes actual handle exits file bytes and console oracles are independent requirements, not public-path or installed-release proof.,
# ]
def test_windows_native_suspended_object_graph():
    from windows_fixture import run_controller, scratch_root, windows_path
    native, source = os.environ.get('NEXUS_RESTART_NATIVE_PYTHON'), os.environ.get('NEXUS_RESTART_SOURCE_ROOT')
    if not (native and source and shutil.which('pwsh.exe')):
        pytest.skip('explicit native Windows dependency/source inputs unavailable')
    scratch = scratch_root('NEXUS_RESTART_TEST_SCRATCH') / ('suspended-objects-' + uuid4().hex)
    run_controller(Path(__file__).with_name('windows_launch_exit_contract.ps1'), scratch,
        ['-SourceRoot', source, '-NativePython', native, '-Scratch', windows_path(scratch),
         '-Mode', 'file', '-FileCases', 'objects'], budget=600)
    out = (scratch / 'controller.stdout.log').read_text(encoding='utf-8-sig', errors='replace')
    err = (scratch / 'controller.stderr.log').read_text(encoding='utf-8-sig', errors='replace')
    assert (scratch / 'exit-code.txt').read_text().strip() == '0', out + err + str(scratch)
    oracle = verify_file_cases(scratch, ('objects',))
    (scratch / 'independent-suspended-object-oracle.json').write_text(json.dumps(oracle, indent=2))
    print(f'Actual suspended object and complete parameter evidence: {scratch}')


def synthetic_public(root, kind='public-start'):
    """Model complete public Start, native-shim or CIM records, never Windows execution."""
    assert kind in {'public-start', 'public-shim', 'public-cim', 'public-start-witness'}
    case = root / kind
    case.mkdir(parents=True)
    target, worker, creator = 444, 777, 20
    caller = creator if kind in {'public-start', 'public-cim', 'public-start-witness'} else 333
    if kind in {'public-start', 'public-cim', 'public-start-witness'}:
        processes = [
            (caller, 999, 111, 'pwsh.exe', 900), (target, creator, 555, 'python.exe', 1000),
            (60, caller, 333, 'pwsh.exe', 1050), (70, target, 444, 'python.exe', 1150),
            (50, caller, 222, 'conhost.exe', 1100), (80, 60, 888, 'conhost.exe', 1200)]
    else:
        processes = [
            (caller, 999, 111, 'python.exe', 900), (60, caller, 333, 'python.exe', 925),
            (90, 60, 444, 'python.exe', 940), (creator, 90, 112, 'python.exe', 950),
            (target, creator, 555, 'python.exe', 1000), (70, target, 444, 'python.exe', 1150),
            (50, caller, 222, 'conhost.exe', 1100), (80, 90, 888, 'conhost.exe', 1200)]
    events = []
    qpc = 0
    for pid, parent, tid, image, birth in processes:
        events.append({'code': 3, 'pid': pid, 'parent_pid': parent, 'tid': tid, 'qpc': qpc,
                       'image': image, 'creation_filetime': birth})
        qpc += 1
    for row in ({'code': 2, 'pid': target, 'tid': worker}, {'code': 2, 'pid': 50, 'tid': 223},
                {'code': 4, 'pid': target, 'tid': worker}, {'code': 4, 'pid': 50, 'tid': 222}):
        events.append({**row, 'qpc': qpc})
        qpc += 1
    for pid, _parent, tid, _image, _birth in reversed(processes):
        events.append({'code': 5, 'pid': pid, 'tid': 223 if pid == 50 else tid,
                       'exit_code': 0, 'qpc': qpc})
        qpc += 1
    result = {'kind': kind, 'caller_pid': caller, 'caller_exit_code': 0,
        'target_pid': target, 'target_exit_code': 0, 'creation_filetime': 1000,
        'actual_handle_observation': True, 'actual_drain_requested': True, 'post_exit_file_released': True,
        'output_worker_tids': [worker], 'events': events}
    if kind == 'public-shim':
        result.update(creator_pid=creator, candidates=[{
            'pid': creator, 'command': 'venv.exe -B -m workflowy_mcp'}])
    elif kind == 'public-cim':
        result.update(cim_cmd_pid=998, cim_command_line='cmd /d /s /c "pwsh -File public-cim-restart.ps1"',
            cim_method='real Win32_Process.Create',
            cim_controller={'pid': 999, 'parent_pid': 998, 'creation_filetime': 899, 'executable': 'pwsh.exe'},
            actual_production_start=True, substituted_start_step=False)
    (case / 'result.json').write_text(json.dumps(result))
    (case / 'created.json').write_text(json.dumps({'pid': target, 'creation_filetime': 1000,
        'primary_thread_id': 555, 'before_resume': True, 'debug_create_event': True}))
    import hashlib
    import subprocess
    interpreter = 'C:\\own\\Scripts\\python.exe'
    target_environment = {'A': 'B'}
    if kind == 'public-shim':
        target_environment['WORKFLOWY_MCP_TRANSPORT'] = 'http'
        target_environment['__PYVENV_LAUNCHER__'] = interpreter
    raw = ('\0'.join(key + '=' + value for key, value in target_environment.items()) + '\0\0').encode('utf-16-le')
    command = ('venv.exe -I -m workflowy_mcp --transport http' if kind in {'public-start', 'public-cim', 'public-start-witness'} else
        subprocess.list2cmdline([interpreter, '-m', 'workflowy_mcp', '--transport', 'http']))
    (case / 'created-snapshot.json').write_text(json.dumps({'before_resume': True,
        'read_only_initial_parameters': True, 'user_cpu_100ns': 0, 'command': command,
        'image': 'python.exe', 'cwd': 'C:\\own',
        'child_venv_hook': ['__PYVENV_LAUNCHER__=' + interpreter],
        'environment_utf16_hex': raw.hex(), 'environment_sha256': hashlib.sha256(raw).hexdigest()}))
    common = {'sentinel_types': dict.fromkeys(OBJECT_NAMES, 10), 'errors': []}
    (case / 'created-objects.json').write_text(json.dumps({'before_original_resume': True,
        'observation_kind': 'suspended-before-original-resume', 'names': list(OBJECT_NAMES),
        'parent_positive': {**common, 'identity': {'pid': creator, 'creation_filetime': 200, 'executable': 'parent.exe'},
            'matches': dict.fromkeys(OBJECT_NAMES, [30])},
        'target': {**common, 'identity': {'pid': target, 'creation_filetime': 1000, 'executable': 'python.exe',
            'user_cpu_100ns': 0}, 'matches': dict.fromkeys(OBJECT_NAMES, [])}}))
    (case / 'objects.json').write_text(json.dumps({'parent': {'pid': creator, 'creation_filetime': 200,
        'executable': 'parent.exe'}, 'sentinels': dict.fromkeys(OBJECT_NAMES, 30)}))
    (root / 'output-census-444-001-post-capture.json').write_text(json.dumps({
        'python_threads': [{'name': 'nexus-output-file', 'ident': worker}]}))
    early = {'console_oracles': {'no_console': True}, 'server_imported': False}
    if kind == 'public-shim':
        early.update(parent_pid=creator, executable=interpreter, base_executable='python.exe')
    (root / 'target-444.ready.json').write_text(json.dumps(early))
    (root / 'late-444.json').write_text(json.dumps({'entered': True, 'managed_retired': True}))
    (case / 'canonical.bin').write_bytes(b''.join(marker.encode() for marker in
        (f'U02-EXIT-FIRST-OUT:{target}\n', f'U02-EXIT-FIRST-ERR:{target}\n', f'U02-EXIT-LATE:{target}\n')))
    if kind == 'public-shim':
        deployments = root / 'deployments'
        deployments.mkdir()
        (deployments / 'selected.json').write_text(json.dumps({
            'interpreter': interpreter, 'environment_path': 'C:\\own'}))
        (case / 'shim-environment.json').write_text(json.dumps({'environment': {'A': 'B'},
            'argv': ['-m'], 'executable': interpreter, 'base_executable': 'python.exe'}))
        (root / 'shim-command.json').write_text(json.dumps({
            'argv': [interpreter, '-B', '-m', 'workflowy_mcp'], 'cwd': 'C:\\own',
            'venv': 'C:\\own', 'transport': 'shim'}))
        messages = [{'jsonrpc': '2.0', 'id': 1, 'result': {}},
                    {'jsonrpc': '2.0', 'id': 2, 'result': {'tools': [{}]}},
                    {'jsonrpc': '2.0', 'id': 3, 'result': {'isError': False}}]
        protocol_bytes = b''.join(json.dumps(row).encode() + b'\n' for row in messages)
        (root / 'shim.stdout.bin').write_bytes(protocol_bytes)
        (root / 'protocol-result.json').write_text(json.dumps({
            'shim_launcher_pid': 90, 'protocol_target_pid': 90, 'transport': 'shim',
            'shim_exit_code': 0, 'catalog_size': 1, 'safe_not_sent_retries': 0,
            'ping': {'result': {'isError': False}}, 'messages': len(messages),
            'stdout_bytes': len(protocol_bytes), 'stdout_lfs': protocol_bytes.count(b'\n'),
            'stdout_sha256': hashlib.sha256(protocol_bytes).hexdigest()}))
    elif kind == 'public-cim':
        command = result['cim_command_line']
        (root / 'cim-method-results.jsonl').write_text(json.dumps({
            'creator': 'real-Win32_Process.Create', 'pid': 998, 'return_value': 0,
            'phase': 'public-cim-caller'}) + '\n')
        (root / 'cim-create-observations.jsonl').write_text(json.dumps({
            'pid': 998, 'creation_filetime': 899, 'image': 'C:\\Windows\\System32\\cmd.exe',
            'expected_command_line': command, 'expected_image': 'C:\\Windows\\System32\\cmd.exe',
            'before_resume': True}) + '\n')
        (root / 'wmi-initial-desktop-intent.jsonl').write_text(json.dumps({
            'pid': 998, 'creation_filetime': 899, 'command_line': command,
            'primary_tid': 4321, 'primary_user_time_ticks': 0,
            'primary_thread_state': 'Wait', 'primary_wait_reason': 'Suspended'}) + '\n')
        (root / 'cim-resume.jsonl').write_text(json.dumps({
            'pid': 998, 'creation_filetime': 899, 'command_line': command, 'primary_tid': 4321}) + '\n')
        (root / 'cim-post-wrapper-placement.jsonl').write_text(json.dumps({
            'pid': 998, 'phase': 'public-cim-caller', 'creation_filetime': 899,
            'primary_tid': 4321, 'job_name': 'Local\\nexus-fixture-model'}) + '\n')
        (root / 'placement-witnesses.jsonl').write_text(json.dumps({
            'parent_pid': 998, 'station': 'Service-0x0-model', 'desktop': 'NexusU02-model', 'uoi_flags': 0,
            'desktop_object_witness': {'available': True, 'same_owned_desktop_object': True}}) + '\n')
        (root / 'process-records').mkdir(exist_ok=True)
        (root / 'process-records' / '999-899.json').write_text(json.dumps({
            'pid': 999, 'creation_filetime': 899, 'executable': 'pwsh.exe'}) + '\n')
        checks = [
            {'phase': 'public-cim-caller-pre-CIM', 'station': 'Service-0x0-model',
             'desktop': 'Service-0x0-model\\NexusU02-model', 'uoi_flags': 0, 'wsf_visible': False},
            {'phase': 'public-cim-caller-before-WMI-resume', 'station': 'Service-0x0-model',
             'desktop': 'Service-0x0-model\\NexusU02-model', 'uoi_flags': 0, 'wsf_visible': False}]
        (root / 'station-prechecks.jsonl').write_text(''.join(json.dumps(row) + '\n' for row in checks))


@pytest.mark.parametrize('fault', [None, 'inherited-job', 'missing-parent-positive', 'executed-before-snapshot',
    'missing-worker-create', 'missing-worker-exit', 'wrong-exit', 'wrong-transport', 'wrong-venv',
    'changed-environment', 'wrong-parent-birth'])
def test_public_create_oracle_rejects_independent_corruptions(tmp_path, fault):
    synthetic_public(tmp_path)
    case = tmp_path / 'public-start'
    if fault in {'inherited-job', 'missing-parent-positive', 'wrong-parent-birth'}:
        path = case / 'created-objects.json'
        value = json.loads(path.read_text())
        if fault == 'inherited-job': value['target']['matches']['job'] = [99]
        elif fault == 'missing-parent-positive': value['parent_positive']['matches']['event'] = []
        else: value['parent_positive']['identity']['creation_filetime'] += 1
        path.write_text(json.dumps(value))
    elif fault in {'executed-before-snapshot', 'wrong-transport', 'wrong-venv', 'changed-environment'}:
        path = case / 'created-snapshot.json'
        value = json.loads(path.read_text())
        if fault == 'executed-before-snapshot': value['user_cpu_100ns'] = 1
        elif fault == 'wrong-transport': value['command'] = 'venv.exe -m workflowy_mcp --transport stdio'
        elif fault == 'wrong-venv': value['child_venv_hook'] = ['__PYVENV_LAUNCHER__=C:\\foreign\\python.exe']
        else: value['environment_sha256'] = 'wrong'
        path.write_text(json.dumps(value))
    elif fault in {'missing-worker-create', 'missing-worker-exit'}:
        path = case / 'result.json'
        value = json.loads(path.read_text())
        code = 2 if fault == 'missing-worker-create' else 4
        value['events'] = [row for row in value['events'] if row['code'] != code]
        path.write_text(json.dumps(value))
    elif fault == 'wrong-exit':
        path = case / 'result.json'
        value = json.loads(path.read_text());value['target_exit_code'] = 1
        path.write_text(json.dumps(value))
    if fault:
        with pytest.raises(AssertionError):
            verify_public_object_case(tmp_path)
    else:
        assert verify_public_object_case(tmp_path)['output_worker_create_exit_events']


@pytest.mark.parametrize('fault', [None, 'wrong-creator', 'wrong-target-command', 'wrong-cwd', 'missing-creator-candidate',
    'changed-target-environment', 'wrong-target-venv', 'protocol-extra-byte', 'protocol-exit', 'protocol-digest'])
def test_public_shim_oracle_rejects_creator_protocol_and_parameter_corruptions(tmp_path, fault):
    synthetic_public(tmp_path, 'public-shim')
    case = tmp_path / 'public-shim'
    if fault == 'wrong-creator':
        path = tmp_path / 'target-444.ready.json'
        value = json.loads(path.read_text());value['parent_pid'] += 1
    elif fault == 'wrong-target-command':
        path = case / 'created-snapshot.json'
        value = json.loads(path.read_text());value['command'] = value['command'].replace(' -m ', ' -I -m ')
    elif fault == 'wrong-cwd':
        path = case / 'created-snapshot.json'
        value = json.loads(path.read_text());value['cwd'] = 'C:\\foreign'
    elif fault == 'missing-creator-candidate':
        path = case / 'result.json'
        value = json.loads(path.read_text());value['candidates'] = []
    elif fault == 'changed-target-environment':
        import hashlib
        path = case / 'created-snapshot.json'
        value = json.loads(path.read_text())
        raw = bytes.fromhex(value['environment_utf16_hex']).replace(b'A\x00=\x00B\x00', b'A\x00=\x00C\x00')
        value['environment_utf16_hex'] = raw.hex();value['environment_sha256'] = hashlib.sha256(raw).hexdigest()
    elif fault == 'wrong-target-venv':
        path = case / 'created-snapshot.json'
        value = json.loads(path.read_text());value['child_venv_hook'] = ['__PYVENV_LAUNCHER__=C:\\foreign\\Scripts\\python.exe']
    elif fault == 'protocol-extra-byte':
        path = tmp_path / 'shim.stdout.bin'
        path.write_bytes(path.read_bytes() + b'U02-EXIT-CONTAMINATION\n')
        value = None
    elif fault in {'protocol-exit', 'protocol-digest'}:
        path = tmp_path / 'protocol-result.json'
        value = json.loads(path.read_text())
        if fault == 'protocol-exit':
            value['shim_exit_code'] = 1
        else:
            value['stdout_sha256'] = '0' * 64
    if fault:
        if value is not None:
            path.write_text(json.dumps(value))
        with pytest.raises(AssertionError):
            verify_public_object_case(tmp_path, 'public-shim')
    else:
        result = verify_public_object_case(tmp_path, 'public-shim')
        assert result['exact_creator_parentage'] and result['complete_command_and_environment_parity']
        assert result['protocol_only_stdout'] and result['safe_not_sent_retries'] == 0


@pytest.mark.parametrize('kind', ['public-start', 'public-shim', 'public-cim'])
@pytest.mark.parametrize('fault', [None, 'missing-process-exit', 'unexpected-terminal', 'unexpected-image',
    'wrong-parent', 'nonzero-child-exit', 'cycle', 'exit-before-create', 'missing-expected-role', 'wrong-role-parent'])
def test_public_debug_process_tree_rejects_incomplete_or_unexpected_graphs(tmp_path, kind, fault):
    synthetic_public(tmp_path, kind)
    path = tmp_path / kind / 'result.json'
    value = json.loads(path.read_text())
    events = value['events']
    if fault == 'missing-process-exit':
        value['events'] = [row for row in events if not (row['code'] == 5 and row['pid'] == 50)]
    elif fault == 'unexpected-terminal':
        value['events'] = events + [
            {'code': 3, 'pid': 60, 'parent_pid': 999, 'tid': 333, 'qpc': 2,
             'image': 'OpenConsole.exe', 'creation_filetime': 1200},
            {'code': 5, 'pid': 60, 'tid': 333, 'exit_code': 0, 'qpc': 5}]
    elif fault == 'unexpected-image':
        next(row for row in events if row['code'] == 3 and row['pid'] == 50)['image'] = 'cmd.exe'
    elif fault == 'wrong-parent':
        next(row for row in events if row['code'] == 3 and row['pid'] == 444)['parent_pid'] += 1
    elif fault == 'nonzero-child-exit':
        next(row for row in events if row['code'] == 5 and row['pid'] == 50)['exit_code'] = 1
    elif fault == 'cycle':
        for row in events:
            if row['code'] == 3 and row['pid'] in {value['caller_pid'], value.get('creator_pid')}:
                row['parent_pid'] = 444
    elif fault == 'exit-before-create':
        next(row for row in events if row['code'] == 3 and row['pid'] == 444)['qpc'] = 99
    elif fault == 'missing-expected-role':
        value['events'] = [row for row in events if row['pid'] != 70]
    elif fault == 'wrong-role-parent':
        next(row for row in events if row['code'] == 3 and row['pid'] == 70)['parent_pid'] = value['caller_pid']
    if fault:
        path.write_text(json.dumps(value))
        with pytest.raises(AssertionError):
            verify_public_object_case(tmp_path, kind)
    else:
        result = verify_public_object_case(tmp_path, kind)
        assert result['complete_debug_process_tree']
        assert result['selected_process_roles']['held_child'] == 70
        role = 'start_controller' if kind in {'public-start', 'public-cim'} else 'protocol_launcher'
        assert result['selected_process_roles'][role] == (60 if kind in {'public-start', 'public-cim'} else 90)
        assert result['terminal_host_images'] == ['conhost.exe'] and not result['unexpected_process_images']


@pytest.mark.parametrize('kind', ['public-start', 'public-shim', 'public-cim'])
@pytest.mark.parametrize('fault', [None, 'missing-last-thread-create', 'missing-initial-thread-exit',
    'thread-exit-before-create', 'duplicate-live-thread', 'unknown-thread-exit', 'wrong-process-exit-thread'])
def test_public_debug_thread_graph_rejects_incomplete_or_unexpected_threads(tmp_path, kind, fault):
    synthetic_public(tmp_path, kind)
    path = tmp_path / kind / 'result.json'
    value = json.loads(path.read_text())
    events = value['events']
    if fault == 'missing-last-thread-create':
        value['events'] = [row for row in events if not (row['code'] == 2 and row['pid'] == 50 and row['tid'] == 223)]
    elif fault == 'missing-initial-thread-exit':
        value['events'] = [row for row in events if not (row['code'] == 4 and row['pid'] == 50 and row['tid'] == 222)]
    elif fault == 'thread-exit-before-create':
        next(row for row in events if row['code'] == 4 and row['pid'] == 50 and row['tid'] == 222)['qpc'] = -1
    elif fault == 'duplicate-live-thread':
        index = next(i for i, row in enumerate(events) if row['code'] == 2 and row['pid'] == 50 and row['tid'] == 223)
        events.insert(index + 1, {'code': 2, 'pid': 50, 'tid': 223, 'qpc': 4.5})
    elif fault == 'unknown-thread-exit':
        index = next(i for i, row in enumerate(events) if row['code'] == 5 and row['pid'] == 50)
        events.insert(index, {'code': 4, 'pid': 50, 'tid': 999, 'qpc': 6.5})
    elif fault == 'wrong-process-exit-thread':
        next(row for row in events if row['code'] == 5 and row['pid'] == 50)['tid'] = 999
    if fault:
        path.write_text(json.dumps(value))
        with pytest.raises(AssertionError):
            verify_public_object_case(tmp_path, kind)
    else:
        result = verify_public_object_case(tmp_path, kind)
        assert result['complete_debug_thread_graph'] and result['thread_count'] == (10 if kind == 'public-shim' else 8)
        assert any(row['initial_thread'] and not row['process_exit'] and row['tid'] == 222 for row in result['threads'])
        assert any(not row['initial_thread'] and row['process_exit'] and row['tid'] == 223 for row in result['threads'])


def test_saved_public_start_debug_process_tree():
    source = os.environ.get('NEXUS_PUBLIC_START_SAVED_RECORD')
    if not source:
        pytest.skip('explicit saved public Start debug-process input required')
    verify_public_object_case(Path(source), 'public-start')


def test_saved_public_shim_debug_process_tree():
    source = os.environ.get('NEXUS_PUBLIC_SHIM_SAVED_RECORD')
    if not source:
        pytest.skip('explicit saved public native-shim debug-process input required')
    verify_public_object_case(Path(source), 'public-shim')


def test_saved_public_cim_debug_process_tree():
    source = os.environ.get('NEXUS_PUBLIC_CIM_SAVED_RECORD')
    if not source:
        pytest.skip('explicit saved public CIM debug-process input required')
    verify_public_object_case(Path(source), 'public-cim')


def test_public_create_oracle_rejects_frozen_observed_binding_record(tmp_path):
    """Old staged binding evidence cannot be relabelled as public debug-create proof."""
    source = os.environ.get('NEXUS_PUBLIC_FROZEN_RECORD')
    if not source:
        pytest.skip('explicit frozen observed-binding input required')
    source_case = Path(source) / 'powershell-objects'
    shutil.copytree(source_case, tmp_path / 'public-start')
    with pytest.raises((AssertionError, FileNotFoundError)):
        verify_public_object_case(tmp_path)


# @beacon[
#   id=windows-launch-file@native-public-suspended-objects,
#   slice_labels=nexus-loading-flow,mci-harness,
#   kind=ast,
#   comment=Selects unchanged public Start through a contained debug-create event; ten exact-parent object classes zero-CPU target exclusions complete initial parameters natural drain exit canonical bytes output-worker events and complete selected process/thread create-exit graphs are independently verified without installed-release or system-wide thread claims.,
# ]
def test_windows_public_suspended_object_graph():
    from windows_fixture import run_controller, scratch_root, windows_path
    native, source = os.environ.get('NEXUS_RESTART_NATIVE_PYTHON'), os.environ.get('NEXUS_RESTART_SOURCE_ROOT')
    if not (native and source and shutil.which('pwsh.exe')):
        pytest.skip('explicit native Windows dependency/source inputs unavailable')
    scratch = scratch_root('NEXUS_RESTART_TEST_SCRATCH') / ('public-objects-' + uuid4().hex)
    run_controller(Path(__file__).with_name('windows_launch_exit_contract.ps1'), scratch,
        ['-SourceRoot', source, '-NativePython', native, '-Scratch', windows_path(scratch),
         '-Mode', 'file', '-FileCases', 'public-start'], budget=600)
    out = (scratch / 'controller.stdout.log').read_text(encoding='utf-8-sig', errors='replace')
    err = (scratch / 'controller.stderr.log').read_text(encoding='utf-8-sig', errors='replace')
    assert (scratch / 'exit-code.txt').read_text().strip() == '0', out + err + str(scratch)
    oracle = verify_public_object_case(scratch)
    (scratch / 'independent-public-create-oracle.json').write_text(json.dumps(oracle, indent=2))
    print(f'Actual public Start suspended object and debug-thread evidence: {scratch}')


# @beacon[
#   id=windows-launch-file@native-public-shim-suspended-objects,
#   slice_labels=nexus-loading-flow,mci-harness,
#   kind=ast,
#   comment=Selects the unchanged native shim through the existing protocol driver and a contained debug-create tree; exact creator parentage ten object classes complete command environment and venv parameters protocol-only stdout natural drain exit canonical bytes output-worker events and complete selected process/thread create-exit graphs are independently required, not installed-release real-WSL or system-wide thread proof.,
# ]
def test_windows_public_shim_suspended_object_graph():
    from windows_fixture import run_controller, scratch_root, windows_path
    native, source = os.environ.get('NEXUS_RESTART_NATIVE_PYTHON'), os.environ.get('NEXUS_RESTART_SOURCE_ROOT')
    if not (native and source and shutil.which('pwsh.exe')):
        pytest.skip('explicit native Windows dependency/source inputs unavailable')
    scratch = scratch_root('NEXUS_RESTART_TEST_SCRATCH') / ('public-shim-' + uuid4().hex)
    run_controller(Path(__file__).with_name('windows_launch_exit_contract.ps1'), scratch,
        ['-SourceRoot', source, '-NativePython', native, '-Scratch', windows_path(scratch),
         '-Mode', 'file', '-FileCases', 'public-shim'], budget=600)
    out = (scratch / 'controller.stdout.log').read_text(encoding='utf-8-sig', errors='replace')
    err = (scratch / 'controller.stderr.log').read_text(encoding='utf-8-sig', errors='replace')
    assert (scratch / 'exit-code.txt').read_text().strip() == '0', out + err + str(scratch)
    oracle = verify_public_object_case(scratch, 'public-shim')
    (scratch / 'independent-public-shim-create-oracle.json').write_text(json.dumps(oracle, indent=2))
    print(f'Actual public native-shim suspended object, parameter and protocol evidence: {scratch}')


def public_cim_fault(root, fault):
    """Apply one CIM-only corruption; the selected target graph stays intact."""
    if fault in {'wrong-controller-parent', 'not-production-start'}:
        path = root / 'public-cim' / 'result.json'
        value = json.loads(path.read_text())
        if fault == 'wrong-controller-parent':
            value['cim_controller']['parent_pid'] += 1
        else:
            value['actual_production_start'] = False
        path.write_text(json.dumps(value))
        return
    name = {
        'wrong-creator': 'cim-method-results.jsonl',
        'resumed-cmd': 'wmi-initial-desktop-intent.jsonl',
        'visible-station': 'station-prechecks.jsonl',
        'missing-placement': 'placement-witnesses.jsonl',
        'wrong-command': 'cim-create-observations.jsonl',
    }[fault]
    path = root / name
    rows = [json.loads(line) for line in path.read_text().splitlines()]
    if fault == 'wrong-creator':
        rows[0]['creator'] = 'not the real provider'
    elif fault == 'resumed-cmd':
        rows[0]['primary_user_time_ticks'] = 1
    elif fault == 'visible-station':
        rows[0]['uoi_flags'] = 1
        rows[0]['wsf_visible'] = True
    elif fault == 'missing-placement':
        rows[0]['desktop_object_witness']['available'] = False
    else:
        rows[0]['expected_command_line'] += ' changed'
    path.write_text(''.join(json.dumps(row) + '\n' for row in rows))


@pytest.mark.parametrize('fault', [None, 'wrong-creator', 'wrong-controller-parent', 'resumed-cmd',
    'visible-station', 'missing-placement', 'wrong-command', 'not-production-start'])
def test_public_cim_oracle_rejects_independent_corruptions(tmp_path, fault):
    synthetic_public(tmp_path, 'public-cim')
    if fault:
        public_cim_fault(tmp_path, fault)
        with pytest.raises(AssertionError):
            verify_public_object_case(tmp_path, 'public-cim')
    else:
        result = verify_public_object_case(tmp_path, 'public-cim')
        assert result['real_wmi_cim'] and result['cim_suspended_zero_cpu']
        assert result['cim_first_wrapper_placement'] and result['cim_station_flags_clear']
        assert result['actual_production_start'] and not result['substituted_start_step']


def test_public_start_scope_does_not_claim_cim_custody(tmp_path):
    """A Start-only result ignores CIM-only evidence, rather than proving it."""
    for fault in ('wrong-creator', 'wrong-controller-parent', 'resumed-cmd',
                  'visible-station', 'missing-placement', 'wrong-command', 'not-production-start'):
        root = tmp_path / fault
        root.mkdir()
        synthetic_public(root, 'public-cim')
        public_cim_fault(root, fault)
        (root / 'public-cim').rename(root / 'public-start')
        result_path = root / 'public-start' / 'result.json'
        result = json.loads(result_path.read_text())
        result['kind'] = 'public-start'
        result_path.write_text(json.dumps(result))
        assert verify_public_object_case(root, 'public-start')['complete_debug_process_tree']


# @beacon[
#   id=windows-launch-file@native-public-cim-suspended-objects,
#   slice_labels=nexus-loading-flow,mci-harness,
#   kind=ast,
#   comment=Selects the unchanged public Restart Start route through real Win32 Process Create with existing suspended-cmd custody and first-wrapper placement before debug attachment; ten object classes complete initial parameters natural drain exit canonical bytes and complete selected process and thread graphs are independently verified without installed-release or full-WSL workload claims.,
# ]
def test_windows_public_cim_suspended_object_graph():
    from windows_fixture import run_controller, scratch_root, windows_path
    native, source = os.environ.get('NEXUS_RESTART_NATIVE_PYTHON'), os.environ.get('NEXUS_RESTART_SOURCE_ROOT')
    if not (native and source and shutil.which('pwsh.exe')):
        pytest.skip('explicit native Windows dependency/source inputs unavailable')
    scratch = scratch_root('NEXUS_RESTART_TEST_SCRATCH') / ('public-cim-' + uuid4().hex)
    run_controller(Path(__file__).with_name('windows_launch_exit_contract.ps1'), scratch,
        ['-SourceRoot', source, '-NativePython', native, '-Scratch', windows_path(scratch),
         '-Mode', 'file', '-FileCases', 'public-cim'], budget=600)
    out = (scratch / 'controller.stdout.log').read_text(encoding='utf-8-sig', errors='replace')
    err = (scratch / 'controller.stderr.log').read_text(encoding='utf-8-sig', errors='replace')
    assert (scratch / 'exit-code.txt').read_text().strip() == '0', out + err + str(scratch)
    oracle = verify_public_object_case(scratch, 'public-cim')
    (scratch / 'independent-public-cim-create-oracle.json').write_text(json.dumps(oracle, indent=2))
    print(f'Actual public CIM suspended object and debug-thread evidence: {scratch}')


def test_file_oracle_keeps_normal_storage_and_best_effort_failures_separate(tmp_path):
    synthetic_files(tmp_path)
    result = verify_file_cases(tmp_path)
    assert len(result['cases']) == 14
    null_rows = [row for row in result['cases'] if row['scenario'] in {'open', 'acl'}]
    assert len(null_rows) == 4 and all(row['actual_file_bytes'] is None for row in null_rows)
    assert {row['scenario'] for row in null_rows} == {'open', 'acl'}


@pytest.mark.parametrize('fault', ['inherited-parent-out', 'inherited-parent-err', 'inherited-extra', 'executed-before-snapshot',
    'wrong-birth', 'wrong-venv', 'wrong-initial-file', 'overwrite-access', 'no-lifetime', 'child-inherits-log',
    'console-list', 'fresh-conout', 'late-worker-alive', 'lost-byte', 'reordered-byte', 'collision-truncated',
    'storage-refusal', 'hidden-storage-error', 'changed-product-flags', 'changed-parent-stdio'])
def test_file_oracle_rejects_independent_graph_and_byte_corruptions(tmp_path, fault):
    synthetic_files(tmp_path)
    case = tmp_path / 'python-normal'
    path = case / 'suspended.json'
    value = json.loads(path.read_text())
    if fault.startswith('inherited-'):
        value['handles'].append({'handle': 100, 'file_id_hex': {
            'inherited-parent-out': 'parent-out', 'inherited-parent-err': 'parent-err', 'inherited-extra': 'extra'}[fault]})
    elif fault == 'executed-before-snapshot':
        value['user_cpu_100ns'] = 1
    elif fault == 'wrong-birth':
        value['creation_filetime'] += 1
    elif fault == 'wrong-venv':
        value['child_venv_hook'] = ['__PYVENV_LAUNCHER__=foreign']
    elif fault == 'overwrite-access':
        value['handles'][0]['granted_access'] |= 2
    elif fault == 'no-lifetime':
        value['handles'].pop()
    else:
        if fault == 'wrong-initial-file':
            path = case / 'created-snapshot.json';value = json.loads(path.read_text())
            value['handles'][0]['file_id_hex'] = 'replacement-file'
        elif fault == 'child-inherits-log':
            path = case / 'child.json';value = json.loads(path.read_text());value['file_ids'] = ['target']
        elif fault in {'console-list', 'fresh-conout'}:
            path = case / 'target.ready.json';value = json.loads(path.read_text())
            value['console_oracles']['get_console_process_list_count' if fault == 'console-list' else 'fresh_conout_opened'] = 1
        elif fault == 'late-worker-alive':
            path = case / 'late.json';value = json.loads(path.read_text());value['worker_alive'] = True
        elif fault in {'lost-byte', 'reordered-byte'}:
            raw_path = case / 'canonical.bin';raw = raw_path.read_bytes()
            raw_path.write_bytes(raw.replace(OUT, b'') if fault == 'lost-byte' else ERR + OUT + MANAGED + LATE)
        elif fault == 'collision-truncated':
            next((tmp_path / 'python-collision/logs').glob('*.closed-*.log')).write_bytes(b'truncated')
        elif fault in {'storage-refusal', 'hidden-storage-error', 'changed-parent-stdio'}:
            path = tmp_path / 'file-results.json';value = json.loads(path.read_text())
            row = next(row for row in value if row['binding'] == 'python' and row['scenario'] == ('open' if fault != 'changed-parent-stdio' else 'normal'))
            row['exit_code' if fault == 'storage-refusal' else 'logging_error' if fault == 'hidden-storage-error' else 'parent_std_unchanged'] = (
                1 if fault == 'storage-refusal' else None if fault == 'hidden-storage-error' else False)
        elif fault == 'changed-product-flags':
            path = tmp_path / 'binding-observation-parity.json';value = json.loads(path.read_text());value['product_flags_unchanged'] = False
    path.write_text(json.dumps(value))
    with pytest.raises(AssertionError):
        verify_file_cases(tmp_path)


# @beacon[
#   id=windows-launch-file@native-graph,
#   role=test_windows_native_launch_file_graph: observed actual binding file graph,
#   slice_labels=nexus-loading-flow,mci-harness,
#   kind=ast,
#   comment=Exercises six real owned path/lock conditions in each binding with exact recorded interpreter exits append bytes collision preservation same-file pre-resume identities caller sentinel exclusion child-only venv and late child-handle facts; observation seams are labelled separately from uninstrumented public product-path proof.,
# ]
def test_windows_native_launch_file_graph():
    from windows_fixture import run_controller, scratch_root, windows_path
    native = os.environ.get('NEXUS_RESTART_NATIVE_PYTHON')
    source = os.environ.get('NEXUS_RESTART_SOURCE_ROOT')
    if not (native and source and shutil.which('pwsh.exe')):
        pytest.skip('explicit native Windows dependency/source inputs unavailable')
    scratch = scratch_root('NEXUS_RESTART_TEST_SCRATCH') / ('file-graph-' + uuid4().hex)
    run_controller(Path(__file__).with_name('windows_launch_exit_contract.ps1'), scratch,
        ['-SourceRoot', source, '-NativePython', native, '-Scratch', windows_path(scratch), '-Mode', 'file'], budget=600)
    out = (scratch / 'controller.stdout.log').read_text(encoding='utf-8-sig', errors='replace')
    err = (scratch / 'controller.stderr.log').read_text(encoding='utf-8-sig', errors='replace')
    assert (scratch / 'exit-code.txt').read_text().strip() == '0', out + err + str(scratch)
    oracle = verify_file_cases(scratch)
    (scratch / 'independent-file-graph-oracle.json').write_text(json.dumps(oracle, indent=2))
    print(f'Observed native file-graph evidence: {scratch}')


def synthetic_faults(root):
    oracle = {'no_console': True, 'get_console_process_list_count': 0, 'get_console_process_list_error': 6,
        'fresh_conout_opened': False, 'fresh_conout_error': 6}
    rows = []
    for pid, mode in enumerate(('disk-full-injected', 'io-injected', 'read-only'), 100):
        case = root / ('fault-' + mode);case.mkdir()
        failed = [b'U02-FAILED-FIRST\n', b'U02-FAILED-SECOND\n', b'U02-FAILED-RETIRE\n']
        value = {'mode': mode, 'drained': {'attempts': 2, 'write_failures': 2, 'error': 'owned append failure'},
            'retired': {'attempts': 3, 'write_failures': 3, 'finalized': True, 'worker_alive': False, 'error': 'owned append failure'},
            'attempted': [{'hex': data.hex(), 'bytes': len(data)} for data in failed], 'capture_errors': [],
            'managed': {'sources': {'fixture.fault': {'failed': {'write_failures': 2}, 'retire': {'write_failures': 1}}}},
            'condition': 'actual read-only OS handle' if mode == 'read-only' else 'injected writer dependency, not a full disk',
            'console_oracles': oracle}
        (case / 'fault-result.json').write_text(json.dumps(value))
        (case / 'target.ready.json').write_text(json.dumps({'pid': pid, 'console_oracles': oracle}))
        (case / 'late.json').write_text(json.dumps({'entered': True, 'managed_retired': True,
            'worker_alive': False, 'console_oracles': oracle}))
        (case / 'canonical.bin').write_bytes(b'U02-AFTER-FAILED-FENCE\nU02-RAW-AFTER-FAILED-RETIRE\n' + LATE)
        rows.append({'mode': mode, 'pid': pid, 'exit_code': 0, 'actual_handle_observation': True,
            'post_exit_file_released': True, 'logging_error': None})
    (root / 'fault-results.json').write_text(json.dumps(rows))


@pytest.mark.parametrize('fault', [None, 'retry', 'lost-failure', 'live-worker', 'forced-exit', 'lost-late', 'future-raw-before-fence'])
def test_managed_fault_oracle_keeps_handled_failures_and_later_raw_bytes_distinct(tmp_path, fault):
    synthetic_faults(tmp_path)
    case = tmp_path / 'fault-disk-full-injected'
    if fault in {'retry', 'lost-failure', 'live-worker'}:
        path = case / 'fault-result.json';value = json.loads(path.read_text())
        if fault == 'retry':
            value['retired']['attempts'] = 4
        elif fault == 'lost-failure':
            value['drained']['write_failures'] = 1
        else:
            value['retired']['worker_alive'] = True
        path.write_text(json.dumps(value))
    elif fault == 'forced-exit':
        path = tmp_path / 'fault-results.json';value = json.loads(path.read_text())
        value[0]['exit_code'] = 1;path.write_text(json.dumps(value))
    elif fault in {'lost-late', 'future-raw-before-fence'}:
        path = case / 'canonical.bin';data = path.read_bytes()
        path.write_bytes(data.replace(LATE, b'') if fault == 'lost-late' else
            b'U02-RAW-AFTER-FAILED-RETIRE\nU02-AFTER-FAILED-FENCE\n' + LATE)
    if fault:
        with pytest.raises(AssertionError):
            verify_fault_cases(tmp_path)
    else:
        assert len(verify_fault_cases(tmp_path)['cases']) == 3


# @beacon[
#   id=windows-launch-file@native-managed-faults,
#   role=test_windows_native_managed_append_fault_liveness: actual native FIFO and retirement,
#   slice_labels=ra-logging,nexus-loading-flow,mci-harness,
#   kind=ast,
#   comment=Runs the real Windows facade through two labelled injected errno cases and actual read-only-handle append failures; exact failed-buffer attempts counters pre-fence handling retirement later raw bytes actual interpreter exit and file release remain separate from full-disk or real HTTP workload claims.,
# ]
def test_windows_native_managed_append_fault_liveness():
    from windows_fixture import run_controller, scratch_root, windows_path
    native = os.environ.get('NEXUS_RESTART_NATIVE_PYTHON')
    source = os.environ.get('NEXUS_RESTART_SOURCE_ROOT')
    if not (native and source and shutil.which('pwsh.exe')):
        pytest.skip('explicit native Windows dependency/source inputs unavailable')
    scratch = scratch_root('NEXUS_RESTART_TEST_SCRATCH') / ('managed-fault-' + uuid4().hex)
    run_controller(Path(__file__).with_name('windows_launch_exit_contract.ps1'), scratch,
        ['-SourceRoot', source, '-NativePython', native, '-Scratch', windows_path(scratch), '-Mode', 'fault'], budget=600)
    out = (scratch / 'controller.stdout.log').read_text(encoding='utf-8-sig', errors='replace')
    err = (scratch / 'controller.stderr.log').read_text(encoding='utf-8-sig', errors='replace')
    assert (scratch / 'exit-code.txt').read_text().strip() == '0', out + err + str(scratch)
    oracle = verify_fault_cases(scratch)
    (scratch / 'independent-managed-fault-oracle.json').write_text(json.dumps(oracle, indent=2))
    print(f'Native managed-append fault evidence: {scratch}')


def synthetic_launch_faults(root):
    """Model create-to-resume fault records only; never a Windows execution."""
    python_rows = []
    for index, kind in enumerate(('create-failure', 'resume-failure')):
        case = root / ('python-' + kind)
        case.mkdir(parents=True)
        (case / 'logs').mkdir()
        pending = f'workflowy-mcp-server-pending-model-{index}.log.tmp'
        opened = [{'handle': number, 'path': 'NUL' if number == 1 else pending if number in (2, 4) else None,
                   'access': 0, 'creation': None} for number in range(1, 5 + (kind == 'resume-failure'))]
        if kind == 'resume-failure':
            opened.extend([{'handle': 8, 'path': None, 'creation_handle': 'thread'},
                           {'handle': 9, 'path': None, 'creation_handle': 'process'}])
        record = {'binding': 'python', 'kind': kind, 'observation_kind': 'synthetic model, not native evidence',
                  'pid': 4100 + index, 'birth': 41000 + index,
                  'error': ({'type': 'FileNotFoundError', 'winerror': 2, 'strerror': 'cannot find the file',
                             'message': '[WinError 2] owned missing interpreter'} if kind == 'create-failure'
                            else {'type': 'RuntimeError', 'message': 'D2 labelled injected resume failure in the create-to-resume window',
                                  'labelled_injected_resume_failure': True}),
                  'opened': opened, 'closed': [item['handle'] for item in opened],
                  'handle_bookkeeping': {'opened': len(opened), 'closed': len(opened),
                                         'every_handle_closed_exactly_once': True},
                  'removed_files': [pending] if kind == 'create-failure' else [f'workflowy-mcp-server-{4100 + index}.log'],
                  'duplicated_into_child': [] if kind == 'create-failure' else [99],
                  'directory_after': []}
        if kind == 'resume-failure':
            (case / 'created.json').write_text(json.dumps({'pid': record['pid'],
                'creation_filetime': record['birth'], 'image': 'python.exe', 'before_resume': True}))
            record['terminated_child'] = {'exited': True, 'exit_code': 1, 'never_resumed': True,
                'user_cpu_100ns': 0, 'kernel_cpu_100ns': 0, 'creation_filetime_still_exact': True,
                'fresh_open_same_birth': None}
        (case / 'launch-fault.json').write_text(json.dumps(record))
        python_rows.append(record)
    (root / 'launch-fault-results.json').write_text(json.dumps(python_rows))
    (root / 'launch-fault-powershell.json').write_text(json.dumps([
        {'binding': 'powershell', 'kind': 'create-failure',
         'error': {'type': 'Win32Exception', 'message': 'CreateProcessW failed for C:\\owned\\missing\\python.exe',
                   'native_error': 2},
         'observation_kind': 'synthetic model, not native evidence',
         'pending_name_recreated_after_failure': True,
         'removed_files': ['workflowy-mcp-server-pending-model-9.log.tmp'], 'directory_after': []},
        {'binding': 'powershell', 'kind': 'resume-failure',
         'disposition': 'honest limit: no real condition fails between creation and resume without a product edit; every intermediate step is best-effort by design',
         'claimed': False}]))
    powershell_case = root / 'powershell-create-failure'
    powershell_case.mkdir()
    (powershell_case / 'observed-stages.jsonl').write_text(json.dumps(
        {'stage': 'opened', 'pid': 0, 'path': 'C:\\owned\\logs\\workflowy-mcp-server-pending-model-9.log.tmp'}) + '\n')


@pytest.mark.parametrize('fault', [None, 'leaked-handle', 'double-close', 'pending-retained', 'wrong-error',
    'phantom-child', 'child-survived', 'resume-cpu', 'wrong-exit-code', 'file-retained', 'missing-limit'])
def test_launch_fault_oracle_rejects_cleanup_and_identity_corruptions(tmp_path, fault):
    synthetic_launch_faults(tmp_path)
    if fault in {'leaked-handle', 'double-close'}:
        path = tmp_path / 'launch-fault-results.json'
        value = json.loads(path.read_text())
        row = next(row for row in value if row['kind'] == 'create-failure')
        if fault == 'leaked-handle':
            row['closed'] = row['closed'][:-1]
            row['handle_bookkeeping'].update(closed=len(row['closed']), every_handle_closed_exactly_once=False)
        else:
            row['closed'] = row['closed'] + [row['closed'][0]]
            row['handle_bookkeeping'].update(closed=len(row['closed']), every_handle_closed_exactly_once=False)
        path.write_text(json.dumps(value))
    elif fault == 'pending-retained':
        path = tmp_path / 'launch-fault-results.json'
        value = json.loads(path.read_text())
        row = next(row for row in value if row['kind'] == 'create-failure' and row['binding'] == 'python')
        row['directory_after'] = ['workflowy-mcp-server-pending-model-0.log.tmp']
        path.write_text(json.dumps(value))
    elif fault == 'wrong-error':
        path = tmp_path / 'launch-fault-powershell.json'
        value = json.loads(path.read_text())
        value[0]['error']['message'] = 'an unrelated soft refusal'
        path.write_text(json.dumps(value))
    elif fault == 'phantom-child':
        (tmp_path / 'powershell-create-failure' / 'created.json').write_text('{"pid": 7}')
    elif fault in {'child-survived', 'resume-cpu', 'wrong-exit-code', 'file-retained'}:
        path = tmp_path / 'launch-fault-results.json'
        value = json.loads(path.read_text())
        row = next(row for row in value if row['kind'] == 'resume-failure')
        if fault == 'child-survived':
            row['terminated_child']['exited'] = False
        elif fault == 'resume-cpu':
            row['terminated_child']['user_cpu_100ns'] = 1
        elif fault == 'wrong-exit-code':
            row['terminated_child']['exit_code'] = 0
        else:
            row['directory_after'] = [f"workflowy-mcp-server-{row['pid']}.log"]
        path.write_text(json.dumps(value))
    elif fault == 'missing-limit':
        path = tmp_path / 'launch-fault-powershell.json'
        value = json.loads(path.read_text())
        path.write_text(json.dumps([row for row in value if row['kind'] != 'resume-failure']))
    if fault:
        with pytest.raises(AssertionError):
            verify_launch_fault_cases(tmp_path)
    else:
        result = verify_launch_fault_cases(tmp_path)
        assert len(result['cases']) == 4
        assert result['cases'][3]['stated_limit'] and not result['cases'][0].get('claimed', False)


def test_saved_launch_fault_evidence():
    """Verify an explicitly selected actual launch-fault record, never a rerun."""
    source = os.environ.get('NEXUS_LAUNCH_FAULT_SAVED_RECORD')
    if not source:
        pytest.skip('explicit saved launch-fault native input required')
    verify_launch_fault_cases(Path(source))


# @beacon[
#   id=windows-launch-file@native-launch-faults,
#   slice_labels=nexus-loading-flow,mci-harness,
#   kind=ast,
#   comment=Selects the create-to-resume fault cells on both unchanged in-process bindings; a real nonexistent-interpreter CreateProcessW failure and a labelled injected resume failure with terminated-never-resumed zero-CPU child, exact handle bookkeeping, product-rule file removal and the stated C-sharp honest limit remain separate from full-volume or other-creator claims.,
# ]
def test_windows_native_launch_fault_cells():
    from windows_fixture import run_controller, scratch_root, windows_path
    native = os.environ.get('NEXUS_RESTART_NATIVE_PYTHON')
    source = os.environ.get('NEXUS_RESTART_SOURCE_ROOT')
    if not (native and source and shutil.which('pwsh.exe')):
        pytest.skip('explicit native Windows dependency/source inputs unavailable')
    scratch = scratch_root('NEXUS_RESTART_TEST_SCRATCH') / ('launch-fault-' + uuid4().hex)
    run_controller(Path(__file__).with_name('windows_launch_exit_contract.ps1'), scratch,
        ['-SourceRoot', source, '-NativePython', native, '-Scratch', windows_path(scratch),
         '-Mode', 'file', '-FileCases', 'launch-fault'], budget=600)
    out = (scratch / 'controller.stdout.log').read_text(encoding='utf-8-sig', errors='replace')
    err = (scratch / 'controller.stderr.log').read_text(encoding='utf-8-sig', errors='replace')
    assert (scratch / 'exit-code.txt').read_text().strip() == '0', out + err + str(scratch)
    oracle = verify_launch_fault_cases(scratch)
    (scratch / 'independent-launch-fault-oracle.json').write_text(json.dumps(oracle, indent=2))
    print(f'Actual create-to-resume launch-fault evidence: {scratch}')


def synthetic_witness(root):
    """Model one continuous public Start witness record, never Windows execution."""
    from windows_semantic_qualification import BODY, DELIVERY, EARLY, FINALIZER, LATE, QUALNAMES
    from windows_launch_graph_fixture import PLANT
    synthetic_public(root, 'public-start-witness')
    target = 444
    oracle = {'no_console': True, 'get_console_process_list_count': 0, 'get_console_process_list_error': 6,
              'fresh_conout_opened': False, 'fresh_conout_error': 6}
    result_path = root / 'public-start-witness' / 'result.json'
    result = json.loads(result_path.read_text())
    result['witness'] = {'workload_complete_gate': True, 'accepted_released_during_drain': True,
                         'finalizer_release_after_entered': True, 'plants_run': True,
                         'real_wsl_client': 'oc_common.WorkflowyHTTP driven from WSL across the NAT boundary'}
    result_path.write_text(json.dumps(result))
    (root / 'target-444.ready.json').write_text(json.dumps({'console_oracles': oracle, 'uoi_flags': 0,
        'server_imported': False, 'no_console': True}))
    (root / 'semantic-wsl-witness.json').write_text(json.dumps({'stage': 'witness', 'pid': target,
        'instance_id': 'model-instance', 'glimpse': {'markdown': 'U02 model render'}, 'dock': {'markdown': 'U02 model dock'},
        'parse': {'qualnames': list(QUALNAMES)}, 'oracle': {'glimpse': {'bytes': 21, 'sha256': 'a' * 64},
            'dock': {'bytes': 15, 'sha256': 'b' * 64}}, 'inventory': {'console_oracles': oracle, 'uoi_flags': 0},
        'real_wsl_adapter': 'oc_common.WorkflowyHTTP'}))
    (root / 'witness-workload-complete.json').write_text(json.dumps({'pid': target,
        'instance_id': 'model-instance', 'job_id': 'D2-native-fixture-job', 'job_status': 'running',
        'renders_nonempty': True, 'parse_exercised': True, 'metrics_stage': 'running',
        'client': 'real WSL oc_common.WorkflowyHTTP'}))
    (root / 'native-metrics-444.json').write_text(json.dumps({'pid': target,
        'output_census': {'console_oracles': oracle, 'uoi_flags': 0}}))
    for name, qpc in (('semantic-early-444.json', 1), ('semantic-body-entered-444.json', 4),
                      ('semantic-body-completed-444.json', 5), ('semantic-finalizer-entered-444.json', 6),
                      ('semantic-finalizer-completed-444.json', 8), ('semantic-late-444.json', 9),
                      ('late-444.json', 10)):
        (root / name).write_text(json.dumps({'pid': target, 'qpc': qpc, 'console_oracles': oracle,
            'uoi_flags': 0, 'entered': True, 'managed_retired': True, 'worker_alive': False,
            'lifecycle': {'phase': 'draining' if 'body-entered' in name else 'running'}}))
    for name in ('job-completed', 'job-started'):
        (root / name).write_text('model witness file')
    (root / 'semantic-delivery.json').write_text(json.dumps({'renders': {'glimpse': 'model'},
        'parse': {'qualnames': list(QUALNAMES)}}))
    (root / 'output-census-444-002-late-finalization.json').write_text(json.dumps(
        {'python_threads': [], 'console_oracles': oracle, 'uoi_flags': 0}))
    canonical = root / 'public-start-witness' / 'canonical.bin'
    canonical.write_bytes(canonical.read_bytes() + EARLY + BODY + FINALIZER + DELIVERY + LATE)
    for name, flags in (('invisible-console', 1), ('default-flag-child', 0)):
        (root / (name + '-placement.json')).write_text(json.dumps({'pid': 900 + flags, 'qpc': 20,
            'console_oracles': {'no_console': False, 'get_console_process_list_count': 1,
                'get_console_process_list_error': 0, 'fresh_conout_opened': True, 'fresh_conout_error': 0}}))
        (root / (name + '.bin')).write_bytes(PLANT)
    (root / 'graph-plants.json').write_text(json.dumps([
        {'name': 'invisible-console', 'exit_code': 0, 'normal_creation_flags': 1,
         'record': {'pid': 901, 'user_cpu_100ns': 0, 'station_precheck': {'uoi_flags': 0}}},
        {'name': 'default-flag-child', 'exit_code': 0, 'normal_creation_flags': 0,
         'record': {'pid': 900, 'user_cpu_100ns': 0, 'station_precheck': {'uoi_flags': 0}}}]))


def witness_fault(root, fault):
    """Apply exactly one corruption to the modelled continuous witness record."""
    from windows_semantic_qualification import FINALIZER
    if fault == 'workload-ungated':
        path = root / 'public-start-witness' / 'result.json'
        value = json.loads(path.read_text()); value['witness']['workload_complete_gate'] = False
        path.write_text(json.dumps(value))
    elif fault == 'render-empty':
        path = root / 'semantic-wsl-witness.json'
        value = json.loads(path.read_text()); value['oracle']['glimpse']['bytes'] = 0
        path.write_text(json.dumps(value))
    elif fault == 'wrong-render-pid':
        path = root / 'semantic-wsl-witness.json'
        value = json.loads(path.read_text()); value['pid'] = 445
        path.write_text(json.dumps(value))
    elif fault in {'console-at-render', 'console-at-drain', 'console-at-finalization', 'late-census-console'}:
        name = {'console-at-render': 'semantic-wsl-witness.json', 'console-at-drain': 'semantic-body-entered-444.json',
                'console-at-finalization': 'semantic-late-444.json',
                'late-census-console': 'output-census-444-002-late-finalization.json'}[fault]
        path = root / name
        value = json.loads(path.read_text())
        if fault == 'console-at-render':
            value['inventory']['console_oracles']['fresh_conout_opened'] = True
        else:
            value['console_oracles']['get_console_process_list_count'] = 1
        path.write_text(json.dumps(value))
    elif fault == 'finalizer-before-body':
        path = root / 'semantic-finalizer-completed-444.json'
        value = json.loads(path.read_text()); value['qpc'] = 3
        path.write_text(json.dumps(value))
    elif fault == 'delivery-missing':
        (root / 'semantic-delivery.json').unlink()
    elif fault == 'plant-escaped':
        path = root / 'default-flag-child-placement.json'
        value = json.loads(path.read_text())
        value['console_oracles'].update(get_console_process_list_count=0, fresh_conout_opened=False,
                                        get_console_process_list_error=6, fresh_conout_error=6)
        path.write_text(json.dumps(value))
    elif fault == 'marker-lost':
        path = root / 'public-start-witness' / 'canonical.bin'
        path.write_bytes(path.read_bytes().replace(FINALIZER, b''))
    elif fault == 'unexpected-role':
        path = root / 'public-start-witness' / 'result.json'
        value = json.loads(path.read_text())
        value['events'].extend([{'code': 3, 'pid': 71, 'parent_pid': 444, 'tid': 710, 'qpc': 5,
                                 'image': 'python.exe', 'creation_filetime': 1300},
                                {'code': 5, 'pid': 71, 'tid': 710, 'exit_code': 0, 'qpc': 9}])
        path.write_text(json.dumps(value))


@pytest.mark.parametrize('fault', [None, 'workload-ungated', 'render-empty', 'wrong-render-pid',
    'console-at-render', 'console-at-drain', 'console-at-finalization', 'late-census-console',
    'finalizer-before-body', 'delivery-missing', 'plant-escaped', 'marker-lost', 'unexpected-role'])
def test_public_witness_oracle_rejects_continuous_evidence_corruptions(tmp_path, fault):
    synthetic_witness(tmp_path)
    if fault:
        witness_fault(tmp_path, fault)
        with pytest.raises(AssertionError):
            verify_public_witness(tmp_path)
    else:
        result = verify_public_witness(tmp_path)
        assert result['console_oracles_all_failed'] and result['planted_default_flag_console_child_caught']
        assert result['witness_checkpoints'] and result['accepted_job_released_during_drain']


def test_saved_public_start_witness():
    source = os.environ.get('NEXUS_PUBLIC_WITNESS_SAVED_RECORD')
    if not source:
        pytest.skip('explicit saved public Start witness input required')
    verify_public_witness(Path(source))


# @beacon[
#   id=windows-launch-file@native-public-witness,
#   slice_labels=nexus-loading-flow,mci-harness,
#   kind=ast,
#   comment=Selects one continuous debug-attached public Start witness from creation through real WSL nonempty GLIMPSE and Dock renders an already-exercised Cartographer parse whole drain with an accepted held child late finalization and natural exit zero with complete process thread create-exit pairing console oracles failing at four checkpoints and the planted default-flag console child still caught; inputs arrive only through the environment with no lane path baked in.,
# ]
def test_windows_public_start_continuous_witness():
    import windows_wsl_clients as clients
    from windows_fixture import run_controller, scratch_root, windows_path
    native = os.environ.get('NEXUS_RESTART_NATIVE_PYTHON')
    source = os.environ.get('NEXUS_RESTART_SOURCE_ROOT')
    snapshot = os.environ.get('NEXUS_DAEMON_FIXES_SNAPSHOT')
    if not (native and source and snapshot and os.name != 'nt' and shutil.which('pwsh.exe')):
        pytest.skip('explicit native Windows dependency/source/saved-cache inputs unavailable')
    companion = Path(os.environ.get('NEXUS_WSL_COMPANION_ROOT',
                                    '/mnt/e/__daniel347x/__Dan_Root/__repos/opencode-companion'))
    wsl_python = os.environ.get('NEXUS_WSL_CLIENT_PYTHON',
        '/mnt/e/__daniel347x/__Dan_Root/__repos/workflowy-nexus-mcp-tools/.venv-wsl/bin/python')
    gateway = subprocess.check_output(['ip', 'route', 'show', 'default'], text=True, timeout=10).split()[2]
    scratch = scratch_root('NEXUS_RESTART_TEST_SCRATCH') / ('public-start-witness-' + uuid4().hex)
    # The saved full-data input reaches the Windows controller only through the
    # environment, translated by WSLENV; nothing about this lane is baked in.
    os.environ['NEXUS_DAEMON_FIXES_SNAPSHOT'] = str(Path(snapshot).resolve())
    inherited = os.environ.get('WSLENV', '')
    os.environ['WSLENV'] = ':'.join([part for part in inherited.split(':') if part
                                     and not part.startswith('NEXUS_DAEMON_FIXES_SNAPSHOT')]
                                    + ['NEXUS_DAEMON_FIXES_SNAPSHOT/wp'])
    observer = None
    observer_fd = None
    streams = []

    def tick(path):
        nonlocal observer, observer_fd, streams
        ready = path / 'witness-ready.json'
        if observer is None and ready.exists():
            row = json.loads(ready.read_text(encoding='utf-8-sig'))
            url = f"http://{gateway}:{row['port']}{row['path']}"
            (path / 'witness-url.json').write_text(json.dumps({'url': url, 'target_pid': row['target_pid']}))
            streams = [(path / 'wsl-witness.stdout.log').open('w'), (path / 'wsl-witness.stderr.log').open('w')]
            observer = subprocess.Popen(
                [wsl_python, str(Path(clients.__file__).with_name('windows_launch_file_fixture.py')),
                 'wsl-witness', '--url', url, '--scratch', str(path), '--companion', str(companion),
                 '--output', str(path / 'wsl-witness-client-ok.json')],
                env=clients.private_environment(url, path / 'witness-home'),
                stdin=subprocess.DEVNULL, stdout=streams[0], stderr=streams[1], start_new_session=True)
            observer_fd = os.pidfd_open(observer.pid)
            clients.write_json(path / 'wsl-witness-owner.json', clients.pid_identity(observer.pid))
        if observer is not None and clients.process_exited(observer_fd) \
                and not (path / 'witness-workload-complete.json').exists():
            for name in ('release-job', 'semantic-release-finalizer'):
                (path / name).write_text('failed observer: ordinary owned cleanup')
            raise AssertionError(f'real WSL witness observer failed: {path}')

    try:
        run_controller(Path(__file__).with_name('windows_launch_exit_contract.ps1'), scratch,
            ['-SourceRoot', source, '-NativePython', native, '-Scratch', windows_path(scratch),
             '-Mode', 'file', '-FileCases', 'public-start-witness'], budget=600, on_tick=tick)
        assert observer is not None, f'witness never exposed its WSL peer: {scratch}'
        assert (scratch / 'wsl-witness-client-ok.json').exists(), f'real WSL witness client failed: {scratch}'
        out = (scratch / 'controller.stdout.log').read_text(encoding='utf-8-sig', errors='replace')
        err = (scratch / 'controller.stderr.log').read_text(encoding='utf-8-sig', errors='replace')
        assert (scratch / 'exit-code.txt').read_text().strip() == '0', out + err + str(scratch)
        oracle = verify_public_witness(scratch)
        (scratch / 'independent-public-witness-oracle.json').write_text(json.dumps(oracle, indent=2))
        print(f'Actual continuous public Start witness evidence: {scratch}')
    finally:
        for stream in streams:
            stream.close()
