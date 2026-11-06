"""Portable saved-record sensitivity beside contained, observed native bindings."""
import json
import ast
import os
from pathlib import Path
import shutil
from uuid import uuid4

import pytest

from windows_launch_file_fixture import SCENARIOS, OUT, ERR, MANAGED, LATE, OLD, verify_file_cases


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


def synthetic_files(root):
    """Model data only. These records do not claim an actual Windows launch."""
    oracle = {'no_console': True, 'get_console_process_list_count': 0, 'get_console_process_list_error': 6,
        'fresh_conout_opened': False, 'fresh_conout_error': 6}
    rows = []
    for binding in ('python', 'powershell'):
        for scenario in SCENARIOS:
            case = root / (binding + '-' + scenario)
            case.mkdir()
            pid = 100 + len(rows)
            path = None if scenario == 'open' else str(case / 'logs' / (
                f'workflowy-mcp-server-{pid}.log' if scenario in {'normal', 'collision', 'lifetime'} else 'workflowy-mcp-server-pending-nonce.log.tmp'))
            channels = {'stdout': {'handle': 10, 'granted_access': 4, 'file_id_hex': 'target'},
                'stderr': {'handle': 11, 'granted_access': 4, 'file_id_hex': 'target'}}
            early = {'pid': pid, 'executable': 'C:\\own\\Scripts\\python.exe', 'console_oracles': oracle,
                'uoi_flags': 0, 'server_imported': False, 'regular_file': scenario != 'open', 'channels': channels,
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
                    'path': None if scenario == 'open' else path, 'capture_errors': ['no file'] if scenario == 'open' else []}),
                ('late.json', {'console_oracles': oracle, 'entered': True, 'managed_retired': True, 'worker_alive': False}),
                ('child.json', {'pid': pid + 1000, 'parent_pid': pid, 'console_oracles': oracle, 'file_ids': []})):
                (case / name).write_text(json.dumps(value))
            if path:
                (case / 'canonical.bin').write_bytes(OUT + ERR + MANAGED + LATE)
            if scenario in {'collision', 'locked-collision'}:
                (case / 'logs').mkdir()
                old = f'workflowy-mcp-server-{pid}.closed-stamp-nonce.log' if scenario == 'collision' else f'workflowy-mcp-server-{pid}.log'
                (case / 'logs' / old).write_bytes(OLD)
            rows.append({'binding': binding, 'scenario': scenario, 'pid': pid, 'creation_filetime': pid * 1000,
                'image': suspended['image'], 'path': path, 'exit_code': 0, 'actual_handle_observation': True,
                'parent_std_unchanged': True, 'parent_hook_before': None, 'parent_hook_after': None,
                'sentinel_ids': ['parent-out', 'parent-err', 'extra'], 'post_exit_file_released': path is not None,
                'logging_error': None if scenario in {'normal', 'collision'} else 'real owned file fault',
                'observation_kind': 'synthetic model, not native evidence'})
    (root / 'file-results.json').write_text(json.dumps(rows))
    (root / 'binding-observation-parity.json').write_text(json.dumps({'reconstructed_exact': True,
        'observation_calls': 4, 'product_flags_unchanged': True, 'product_api_calls_unchanged': True}))


def test_file_oracle_keeps_normal_storage_and_best_effort_failures_separate(tmp_path):
    synthetic_files(tmp_path)
    result = verify_file_cases(tmp_path)
    assert len(result['cases']) == 12
    null_rows = [row for row in result['cases'] if row['scenario'] == 'open']
    assert len(null_rows) == 2 and all(row['actual_file_bytes'] is None for row in null_rows)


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
