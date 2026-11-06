"""Replacement constructor controls and explicitly selected real native proof."""
import hashlib
import json
import os
from pathlib import Path
import shutil
from uuid import uuid4

import pytest

from windows_launch_replacement_fixture import verify_replacement


def synthetic_replacement(root):
    """Saved-record model only, never a native or temporal evidence witness."""
    oracle = {'console_oracles': {'get_console_process_list_count': 0, 'get_console_process_list_error': 6,
        'fresh_conout_opened': False, 'fresh_conout_error': 6, 'no_console': True}}
    def save(name, value):
        (root / (name + '.json')).write_text(json.dumps(value))
    def tool(pid, prefix, overlay):
        return {'structured_content': {'pid': pid, 'prefix': prefix, 'package_file': overlay + '\\server.py', 'placement': oracle}}
    save('replacement-inputs', {'old_commit': 'a' * 40, 'new_commit': 'b' * 40,
        'old_venv': 'old', 'new_venv': 'new', 'old_overlay': 'old-source', 'new_overlay': 'new-source'})
    stdout = b'{"jsonrpc":"2.0"}\n' * 3
    (root / 'shim.stdout.bin').write_bytes(stdout)
    save('protocol-result', {'shim_exit_code': 0, 'messages': 3, 'ping_replies': [{'result': {}}], 'stdout_bytes': len(stdout),
        'stdout_sha256': hashlib.sha256(stdout).hexdigest()})
    save('replacement-outcome', {'old_exit': 0, 'new_exit': 0, 'old_actual_handle': 42, 'new_actual_handle': 43,
        'old_snapshot': {'pid': 10, 'instance_id': 'old', 'daemon': {'commit': 'a' * 40}},
        'new_snapshot': {'pid': 11, 'instance_id': 'new', 'daemon': {'commit': 'b' * 40}},
        'old_process': {'exit_filetime': 100}, 'new_process': {'creation_filetime': 101},
        'old_identity_tool': tool(10, 'old', 'old-source'), 'new_identity_tool': tool(11, 'new', 'new-source'),
        'selection_after': {'commit': 'a' * 40}, 'identity_kind': 'model'})
    save('replacement-observe-0-20', {'relation': 'local_newer', 'replacement_capable': True,
        'local': {'commit': 'b' * 40}, 'peer': {'commit': 'a' * 40}})
    save('replacement-control-0-20', {'method': 'POST', 'request': {'body': {'expected_instance_id': 'old',
        'target_identity': {'commit': 'b' * 40}}}})
    names = ('body-start', 'body-draining', 'body-complete', 'finalizer-enter', 'delivery', 'finalizer-complete')
    delivery = b'U02-REPLACEMENT-ACCEPTED-DELIVERY\n'
    for index, name in enumerate(names):
        save('replacement-' + name + '-10', {'qpc': index, 'sha256': hashlib.sha256(delivery).hexdigest()})
    (root / 'replacement-delivery.bin').write_bytes(delivery)
    for name in ('body-held', 'finalizer-held'):
        save('replacement-' + name + '-20', {'old_alive': True})
    save('replacement-refresh-complete-11', {'qpc': 6})
    save('result', {'targets': [{'pid': pid, 'exit_code': 0, 'actual_handle_observation': True,
        'post_exit_file_released': True} for pid in (10, 11)]})
    for pid in (10, 11):
        save(f'target-{pid}.ready', {**oracle, 'server_imported': False, 'output_imported': False,
            'channels': {'stdout': {'file_id_hex': 'file'}, 'stderr': {'file_id_hex': 'file'}},
            'read_lifetime_handles': [1], 'delete_file_error': 32})
        save(f'late-{pid}', {**oracle, 'entered': True, 'managed_retired': True})
        data = f'U02-EXIT-FIRST-OUT:{pid}\nU02-EXIT-FIRST-ERR:{pid}\nU02-EXIT-LATE:{pid}\n'.encode()
        if pid == 10:
            data += b'U02-REPLACEMENT-FINALIZER\n'
        (root / f'canonical-{pid}.bin').write_bytes(data)


@pytest.mark.parametrize('fault', [None, 'selected', 'own-venv', 'own-source', 'wrong-target', 'same-instance',
    'not-capable', 'missing-post', 'cut-finalizer', 'no-refresh', 'overlap', 'wrapper-exit', 'console',
    'fresh-conout', 'lost-tail', 'duplicate-finalizer', 'no-release', 'protocol'])
def test_replacement_oracle_rejects_independent_corruptions(tmp_path, fault):
    synthetic_replacement(tmp_path)
    if fault is None:
        assert verify_replacement(tmp_path)['new_pid'] == 11
        return
    name = {'not-capable': 'replacement-observe-0-20', 'missing-post': 'replacement-control-0-20',
        'cut-finalizer': 'replacement-finalizer-complete-10', 'no-refresh': 'replacement-refresh-complete-11',
        'console': 'target-11.ready', 'fresh-conout': 'late-11', 'no-release': 'result'}.get(fault, 'replacement-outcome')
    path = tmp_path / (name + '.json'); row = json.loads(path.read_text())
    if fault == 'selected': row['selection_after']['commit'] = 'b' * 40
    elif fault == 'own-venv': row['new_identity_tool']['structured_content']['prefix'] = 'old'
    elif fault == 'own-source': row['new_identity_tool']['structured_content']['package_file'] = 'old-source\\server.py'
    elif fault == 'wrong-target': row['new_snapshot']['daemon']['commit'] = 'a' * 40
    elif fault == 'same-instance': row['new_snapshot']['instance_id'] = 'old'
    elif fault == 'not-capable': row['replacement_capable'] = False
    elif fault == 'missing-post': row['method'] = 'GET'
    elif fault == 'cut-finalizer': row['qpc'] = 1
    elif fault == 'no-refresh': row['qpc'] = 0
    elif fault == 'overlap': row['new_process']['creation_filetime'] = 99
    elif fault == 'wrapper-exit': row['new_exit'] = 1
    elif fault == 'console': row['console_oracles']['get_console_process_list_count'] = 1
    elif fault == 'fresh-conout': row['console_oracles']['fresh_conout_opened'] = True
    elif fault == 'no-release': row['targets'][1]['post_exit_file_released'] = False
    elif fault in {'lost-tail', 'duplicate-finalizer'}:
        raw = tmp_path / 'canonical-10.bin'; data = raw.read_bytes()
        raw.write_bytes(data.replace(b'U02-EXIT-LATE:10\n', b'') if fault == 'lost-tail' else data + b'U02-REPLACEMENT-FINALIZER\n')
    elif fault == 'protocol': (tmp_path / 'shim.stdout.bin').write_bytes(b'diagnostic\n')
    path.write_text(json.dumps(row))
    with pytest.raises(AssertionError):
        verify_replacement(tmp_path)


def test_replacement_constructor_keeps_own_install_and_stale_selection_distinct():
    controller = Path(__file__).with_name('windows_launch_replacement_contract.ps1').read_text()
    driver = Path(__file__).with_name('windows_launch_replacement_fixture.py').read_text()
    assert "oldRecord.commit=$oldCommit" in controller
    assert "Start-NexusHiddenFixtureProcess -Executable $Python" in controller
    assert "[IO.File]::WriteAllText($selection,($oldRecord|ConvertTo-Json))" in controller
    assert "[old_python, '-m', 'workflowy_mcp', '--transport', 'http']" in driver
    assert "shim_driver(retry_not_sent=True)" in driver
    assert "protocol(sys.executable)" in driver
    assert "replacement-body-draining" in driver and "replacement-finalizer-enter" in driver
    assert "old.poll() is None" in driver
    assert "private-source-overlay-not-installed-revision" in controller
    assert 'AttachState.restart_or_join =' not in driver and 'AttachState.replacement_ready =' not in driver


def test_replacement_bootstrap_adds_dependencies_before_shim_observation():
    controller = Path(__file__).with_name('windows_launch_replacement_contract.ps1').read_text()
    assert controller.index('site.addsitedir($DependencySite)') < controller.index('import windows_launch_replacement_fixture;')


def test_exited_identity_uses_retained_times_and_previously_observed_image(monkeypatch):
    from windows_launch_replacement_fixture import exited_identity
    import windows_launch_graph_fixture as graph
    class NativeTimes:
        def GetProcessTimes(self, handle, birth, exited, kernel, user):
            assert handle == 42
            birth._obj.value, exited._obj.value = 100, 200
            return True
    monkeypatch.setattr(graph, 'api', lambda: NativeTimes())
    monkeypatch.setattr(graph, 'identity', lambda *args: pytest.fail('no image query after actual exit'))
    record = {'pid': 10, 'creation_filetime': 100, 'executable': 'owned-python.exe'}
    assert exited_identity(42, record) == {**record, 'exit_filetime': 200}
    with pytest.raises(AssertionError):
        exited_identity(42, {**record, 'creation_filetime': 101})


@pytest.mark.parametrize('field,value', [(None, None), ('code', 'upstream_outcome_unknown'),
    ('outcome', 'unknown'), ('retryable', False), ('isError', False)])
def test_native_protocol_retry_requires_explicit_typed_not_sent(field, value):
    from windows_launch_exit_fixture import is_not_sent_restarting
    row = {'result': {'isError': True, 'structuredContent': {'error': {
        'code': 'restarting', 'outcome': 'not_sent', 'retryable': True}}}}
    if field == 'isError': row['result'][field] = value
    elif field: row['result']['structuredContent']['error'][field] = value
    assert is_not_sent_restarting(row) is (field is None)


# @beacon[
#   id=windows-launch-replacement@native,
#   role=test_windows_native_shim_replacement: contained own-venv negotiation,
#   slice_labels=nexus-loading-flow,mci-harness,
#   kind=ast,
#   comment=Runs actual native shim replacement on separately pinned private overlays with a deliberately old selected deployment; records accepted finalizer delivery actual handles natural exits file bytes and independent no-console facts without installed-revision or WSL workload promotion.,
# ]
def test_windows_native_shim_replacement():
    from windows_fixture import run_controller, scratch_root, windows_path
    native, source = os.environ.get('NEXUS_RESTART_NATIVE_PYTHON'), os.environ.get('NEXUS_RESTART_SOURCE_ROOT')
    if not (native and source and shutil.which('pwsh.exe')):
        pytest.skip('explicit native Windows dependency/source inputs unavailable')
    scratch = scratch_root('NEXUS_RESTART_TEST_SCRATCH') / ('replacement-' + uuid4().hex)
    run_controller(Path(__file__).with_name('windows_launch_exit_contract.ps1'), scratch,
        ['-SourceRoot', source, '-NativePython', native, '-Scratch', windows_path(scratch),
         '-Mode', 'replacement'], budget=420)
    output = ''.join((scratch / name).read_text(encoding='utf-8-sig', errors='replace')
        for name in ('controller.stdout.log', 'controller.stderr.log'))
    assert (scratch / 'exit-code.txt').read_text().strip() == '0', output + str(scratch)
    oracle = verify_replacement(scratch)
    (scratch / 'independent-replacement-oracle.json').write_text(json.dumps(oracle, indent=2))
    print(f'Actual native replacement evidence: {scratch}')
