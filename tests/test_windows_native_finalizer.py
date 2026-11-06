"""Actual DLL construction, model corruption controls and one owned native cell."""
import hashlib
import json
import os
from pathlib import Path
import shutil
from uuid import uuid4

import pytest

from windows_native_finalizer import APIS, MAGIC, PAYLOAD_BYTES, RECORD, build, payload, records, verify


def test_native_dll_constructor_is_import_free_and_retains_its_actual_inputs(tmp_path):
    binary = build(tmp_path / 'build')
    record = json.loads(binary.with_name('build.json').read_text())
    assert record['files']['NativeFinalizer.dll']['sha256'] == hashlib.sha256(binary.read_bytes()).hexdigest()
    assert all(row['exit_code'] == 0 for row in record['commands'])
    assert len(MAGIC) == 16 and RECORD.size == 272
    raw = payload(1, 2)
    assert len(raw) == PAYLOAD_BYTES and raw.startswith(b'U02-DLL-PAYLOAD:ph=1:ch=2:')
    assert raw[:29] == raw[-29:] and raw.count(b'\n') > 500


def synthetic(root):
    """Model records only, never Windows execution or native provenance."""
    oracle = {'console_oracles': {'get_console_process_list_count': 0, 'get_console_process_list_error': 6,
        'fresh_conout_opened': False, 'fresh_conout_error': 6, 'no_console': True}}
    binary = root / 'NativeFinalizer.dll';binary.write_bytes(b'model DLL, not executable')
    loaded = {'pid': 10, 'managed_retired': False, 'sha256': hashlib.sha256(binary.read_bytes()).hexdigest(),
        'original_handles': [100, 101], 'retained_handles': [200, 201],
        'retained_files': [{'file_id_hex': '11' * 24}] * 2, **oracle}
    (root / 'dll-load-10.json').write_text(json.dumps(loaded))
    (root / 'dll-native-construction.json').write_text(json.dumps({'file_sha256': loaded['sha256'],
        'controller_pid': 1, 'module_handle': 2, 'configure': 3, 'execute': 4}))
    import struct
    addresses = list(range(1000, 1012))
    config_bytes = struct.pack('<16Q', *addresses, *loaded['original_handles'], *loaded['retained_handles'])
    (root / 'dll-config-10.json').write_text(json.dumps({'pid': 10, 'before_configure': True,
        'qpc_ticks': 5, 'qpc_frequency': 10, 'config_hex': config_bytes.hex(),
        'config_sha256': hashlib.sha256(config_bytes).hexdigest(), 'original_handles': loaded['original_handles'],
        'retained_handles': loaded['retained_handles'], 'modules': {'model.dll': {'bytes': 1, 'sha256': 'model'}},
        'apis': [{'name': APIS[index], 'address': address, 'module': 'model.dll', 'module_base': 900,
            'module_offset': address - 900} for index, address in enumerate(addresses)]}))
    (root / 'dll-python-late-10.json').write_text(json.dumps({'pid': 10, 'managed_retired': True, 'worker_alive': False, **oracle}))
    data = bytearray()
    for phase in (1, 2, 3):
        if phase == 3:
            data.extend(b'U02-EXIT-LATE:10\n')
        data.extend(payload(phase, 1) + payload(phase, 2))
        numbers = [1, phase, 0 if phase == 3 else 0xffffffff, int(phase == 3), 10, 0, 6, 0, 6,
            3, PAYLOAD_BYTES, PAYLOAD_BYTES, 0, 0, 15, 15]
        data.extend(RECORD.pack(MAGIC, *numbers, phase * 10, 100 + phase, 100, 101, 100, 101, 200, 201,
            bytes.fromhex('11' * 96), *([0] * 8)))
    return {'pid': 10, 'creation_filetime': 1, 'exit_filetime': 200}, {
        'channels': {'stdout': {'file_id_hex': '11' * 24}}}, bytes(data)


@pytest.mark.parametrize('fault', [None, 'missing-detach', 'dynamic-unload', 'termination-false', 'console-list',
    'fresh-conout', 'wrong-file', 'inherited-handle', 'short-write', 'missing-payload', 'duplicate-record',
    'wrong-pid', 'after-exit', 'late-worker', 'binary-drift', 'late-before-retirement', 'construction-drift', 'config-pointer', 'reordered-payloads'])
def test_native_dll_oracle_rejects_independent_corruptions(tmp_path, fault):
    target, early, data = synthetic(tmp_path)
    row = records(data)[-1]
    values = list(RECORD.unpack_from(data, row['offset']))
    if fault in {'dynamic-unload', 'termination-false', 'console-list', 'fresh-conout', 'inherited-handle',
                 'short-write', 'wrong-pid', 'after-exit', 'wrong-file'}:
        if fault == 'dynamic-unload': values[2] = 4
        elif fault == 'termination-false': values[4] = 0
        elif fault == 'console-list': values[6] = 1
        elif fault == 'fresh-conout': values[8] = 1
        elif fault == 'inherited-handle': values[26] = 1
        elif fault == 'short-write': values[11] -= 1
        elif fault == 'wrong-pid': values[5] += 1
        elif fault == 'after-exit': values[18] = target['exit_filetime'] + 1
        elif fault == 'wrong-file': values[25] = b'\x22' * 96
        data = data[:row['offset']] + RECORD.pack(*values) + data[row['offset'] + RECORD.size:]
    elif fault == 'missing-detach': data = data[:row['offset']]
    elif fault == 'missing-payload': data = data.replace(payload(3, 1), b'')
    elif fault == 'reordered-payloads':
        # Both are complete and before the footer, but this one native producer
        # called stdout before retained stderr. No global inter-route order is promised.
        first, second = payload(1, 1), payload(1, 2)
        left, right = data.index(first), data.index(second)
        data = data[:left] + second + data[left + len(first):right] + first + data[right + len(second):]
    elif fault == 'duplicate-record': data += bytes.fromhex(row['hex'])
    elif fault == 'binary-drift': (tmp_path / 'NativeFinalizer.dll').write_bytes(b'drift')
    elif fault == 'construction-drift':
        path = tmp_path / 'dll-native-construction.json';value = json.loads(path.read_text())
        value['file_sha256'] = 'unrelated DLL';path.write_text(json.dumps(value))
    elif fault == 'config-pointer':
        path = tmp_path / 'dll-config-10.json';value = json.loads(path.read_text())
        value['apis'][0]['address'] += 1;path.write_text(json.dumps(value))
    elif fault in {'late-worker', 'late-before-retirement'}:
        path = tmp_path / 'dll-python-late-10.json';value = json.loads(path.read_text())
        value['worker_alive' if fault == 'late-worker' else 'managed_retired'] = fault == 'late-worker'
        path.write_text(json.dumps(value))
    if fault:
        with pytest.raises(AssertionError):
            verify(tmp_path, target, early, data)
    else:
        assert verify(tmp_path, target, early, data)['native_dll_finalizer_entered']


def test_native_dll_bootstrap_is_selected_before_product_owner_and_after_custody():
    root = Path(__file__).parent
    graph = (root / 'windows_launch_graph_fixture.py').read_text()
    controller = (root / 'windows_launch_graph_contract.ps1').read_text()
    assert graph.index('atexit.register(late)') < graph.index('def configure(server, lane)')
    assert 'from windows_native_finalizer import load' in graph and 'dll = verify(root, row, early, data)' in graph
    assert controller.index("'native-DLL-before-execution'") < controller.index("$driver=Start-NexusHiddenFixtureProcess")
    source = (root / 'windows_native_finalizer.c').read_text()
    assert 'if(reason==0) witness(reserved?3:4,reason,reserved!=0);' in source
    assert 'Python callback' in source and 'cfg.write(cfg.retained_out' in source


def test_saved_native_dll_evidence():
    from windows_launch_graph_fixture import verify_graph
    saved = os.environ.get('NEXUS_NATIVE_DLL_SAVED_RECORD')
    if not saved:
        pytest.skip('no explicitly selected saved native DLL execution')
    root = Path(saved)
    manifest = json.loads((root / 'source-manifest.json').read_text())
    assert manifest['commit'] == os.environ['NEXUS_NATIVE_DLL_SAVED_COMMIT']
    assert manifest['tree_hash'] == manifest['head_tree'] == os.environ['NEXUS_NATIVE_DLL_SAVED_TREE']
    assert verify_graph(root)['native_dll']['native_dll_finalizer_entered']


# @beacon[
#   id=windows-native-finalizer@native-test,
#   slice_labels=nexus-loading-flow,ra-logging,mci-harness,
#   kind=ast,
#   comment=Runs only the affected private DLL cell through the existing contained native-shim graph with accepted work blocked caller originals and paused viewer; actual OS process detach exact bytes console primitives and natural interpreter exit remain distinct from portable models and real WSL qualification.,
# ]
def test_windows_native_dll_execution_and_process_detach():
    from windows_fixture import run_controller, scratch_root, windows_path
    from windows_launch_graph_fixture import verify_graph
    native, source = os.environ.get('NEXUS_RESTART_NATIVE_PYTHON'), os.environ.get('NEXUS_RESTART_SOURCE_ROOT')
    if not (native and source and shutil.which('pwsh.exe')):
        pytest.skip('explicit native Windows dependency/source inputs unavailable')
    root = scratch_root('NEXUS_RESTART_TEST_SCRATCH')
    root.mkdir(parents=True, exist_ok=True)
    scratch = root / ('graph-dll-' + uuid4().hex)
    build(scratch.with_name(scratch.name + '-build'))
    run_controller(Path(__file__).with_name('windows_launch_exit_contract.ps1'), scratch,
        ['-SourceRoot', source, '-NativePython', native, '-Scratch', windows_path(scratch),
         '-Mode', 'graph', '-GraphCase', 'dll'], budget=360)
    out = (scratch / 'controller.stdout.log').read_text(encoding='utf-8-sig', errors='replace')
    err = (scratch / 'controller.stderr.log').read_text(encoding='utf-8-sig', errors='replace')
    assert (scratch / 'exit-code.txt').read_text().strip() == '0', out + err + str(scratch)
    oracle = verify_graph(scratch)
    (scratch / 'independent-native-dll-oracle.json').write_text(json.dumps(oracle, indent=2))
    print(f'Actual private native DLL execution and detach evidence: {scratch}')
