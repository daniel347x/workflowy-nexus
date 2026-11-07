"""Portable sensitivity controls and separately selected contained native graphs."""
import hashlib
import json
import os
from pathlib import Path
import shutil
from uuid import uuid4

import pytest

from windows_launch_graph_fixture import DIAGNOSTICS, MANAGED, PLANT, PROGRESS, no_console_oracle, tool_result, verify_graph


def synthetic_graph(root, case='hold-start'):
    oracle = {'get_console_process_list_count': 0, 'get_console_process_list_error': 6,
              'fresh_conout_opened': False, 'fresh_conout_error': 6, 'no_console': True}
    target = {'pid': 10, 'creation_filetime': 100, 'executable': 'owned-python.exe'}
    (root / 'result.json').write_text(json.dumps({'graph_case': case, 'targets': [{'pid': 10,
        'actual_handle_observation': True, 'exit_code': 0, 'post_exit_file_released': True}]}))
    (root / 'graph-outcome.json').write_text(json.dumps({'case': case, 'target': target,
        'outcome': {'actual_handle_exit': 0, 'accepted_fixture_child_completed': True, 'qpc': 4},
        'both_original_writes_still_pending_at_actual_target_exit': True,
        'viewer_still_paused_at_actual_target_exit': True, 'initial_bytes': 10, 'progress_bytes': 20}))
    (root / 'caller-holds-started.json').write_text(json.dumps({'after_target_creation': True,
        'buffered': [4096, 4096], 'fill_entered': [{'entered_qpc': 1}, {'entered_qpc': 1}], 'qpc': 2}))
    names = ('event', 'mutex', 'guard', 'extra_pipe', 'caller_stdout', 'caller_stderr')
    for name, included in [('caller-inherited-objects', True), ('target-excluded-objects', False)]:
        (root / (name + '.json')).write_text(json.dumps({'identity': target, 'errors': [],
            'matches': {name: [20] if included else [] for name in names}, 'sentinel_types': {name: 42 for name in names}}))
    (root / 'target-10.ready.json').write_text(json.dumps({'console_oracles': oracle,
        'channels': {'stdout': {'file_id_hex': 'file'}, 'stderr': {'file_id_hex': 'file'}},
        'read_lifetime_handles': [3], 'delete_file_error': 32}))
    (root / 'late-10.json').write_text(json.dumps({'console_oracles': oracle, 'entered': True, 'managed_retired': True}))
    (root / 'canonical-10.bin').write_bytes(PROGRESS + MANAGED + b'U02-EXIT-FIRST-OUT:10\nU02-EXIT-FIRST-ERR:10\nU02-EXIT-LATE:10\n'
        + b'\n'.join(DIAGNOSTICS.values()) + b'\n')
    (root / 'diagnostics-10.json').write_text(json.dumps({'retained_handler_before_adoption': True,
        'expected_occurrences': {name: 1 for name in DIAGNOSTICS}, 'sample': {'debug_enabled': False, 'file_observation': {},
        'sources': {'fixture.graph.policy': {name: {'seen': 1, decision: 1}
            for name, decision in [('cut', 'cut'), ('debug', 'debug_muted'), ('keep', 'emitted')]}}}}))
    if case == 'crt':
        rows = []
        path = root / 'canonical-10.bin'
        with path.open('ab') as output:
            for library in ('ucrtbase', 'msvcrt'):
                for fd in (1, 2):
                    payload = f'U02-GRAPH-CRT-{library}-{fd}'.encode() + b'\xfe'
                    output.write(payload)
                    rows.append({'library': library, 'fd': fd, 'payload_hex': payload.hex(),
                        'expected_bytes': len(payload), 'actual_bytes': len(payload), 'mode_and_table_unchanged': True,
                        'physical_lfs': 0, 'file': {'file_id_hex': 'file'}})
        (root / 'crt-10.json').write_text(json.dumps(rows))


@pytest.mark.parametrize('case', ['hold-start', 'hold-shim'])
def test_graph_oracle_accepts_only_its_saved_scope(tmp_path, case):
    synthetic_graph(tmp_path, case)
    assert verify_graph(tmp_path)['actual_exit'] == 0


@pytest.mark.parametrize('fault', ['early-hold', 'one-channel', 'not-blocked', 'caller-not-inherited',
    'target-inherits-event', 'target-inherits-pipe', 'incomplete-handle-scan', 'wrong-birth',
    'wrapper-exit', 'unfinished-child', 'viewer-running', 'released-pipes', 'lost-native-byte',
    'duplicate-managed', 'console', 'fresh-conout', 'no-late', 'no-release'])
def test_graph_oracle_rejects_independent_corruptions(tmp_path, fault):
    synthetic_graph(tmp_path)
    file, field, value = {
        'early-hold': ('caller-holds-started', 'after_target_creation', False),
        'one-channel': ('caller-holds-started', 'buffered', [4096, 0]),
        'not-blocked': ('caller-holds-started', 'fill_entered', [{'returned_qpc': 1}, {}]),
        'viewer-running': ('graph-outcome', 'viewer_still_paused_at_actual_target_exit', False),
        'released-pipes': ('graph-outcome', 'both_original_writes_still_pending_at_actual_target_exit', False),
        'no-late': ('late-10', 'entered', False),
    }.get(fault, ('graph-outcome', 'unchanged', True))
    path = tmp_path / (file + '.json'); row = json.loads(path.read_text()); row[field] = value
    path.write_text(json.dumps(row))
    if fault in {'caller-not-inherited', 'target-inherits-event', 'target-inherits-pipe', 'incomplete-handle-scan', 'wrong-birth'}:
        path = tmp_path / ('caller-inherited-objects.json' if fault == 'caller-not-inherited' else 'target-excluded-objects.json')
        row = json.loads(path.read_text())
        if fault == 'caller-not-inherited': row['matches']['guard'] = []
        elif fault == 'incomplete-handle-scan': row['errors'] = [{'handle': 42, 'error': 6}]
        elif fault == 'wrong-birth': row['identity']['creation_filetime'] += 1
        else: row['matches']['event' if fault.endswith('event') else 'extra_pipe'] = [99]
        path.write_text(json.dumps(row))
    elif fault in {'wrapper-exit', 'unfinished-child'}:
        path = tmp_path / 'graph-outcome.json';row = json.loads(path.read_text())
        row['outcome']['actual_handle_exit' if fault == 'wrapper-exit' else 'accepted_fixture_child_completed'] = 1 if fault == 'wrapper-exit' else False
        path.write_text(json.dumps(row))
    elif fault in {'lost-native-byte', 'duplicate-managed'}:
        path = tmp_path / 'canonical-10.bin'; data = path.read_bytes()
        path.write_bytes(data.replace(PROGRESS, b'') if fault == 'lost-native-byte' else data + MANAGED)
    elif fault in {'console', 'fresh-conout'}:
        path = tmp_path / 'target-10.ready.json';row = json.loads(path.read_text())
        row['console_oracles']['get_console_process_list_count' if fault == 'console' else 'fresh_conout_opened'] = 1
        path.write_text(json.dumps(row))
    elif fault == 'no-release':
        path = tmp_path / 'result.json';row = json.loads(path.read_text())
        row['targets'][0]['post_exit_file_released'] = False;path.write_text(json.dumps(row))
    with pytest.raises(AssertionError):
        verify_graph(tmp_path)


@pytest.mark.parametrize('count,fresh', [(1, False), (0, True), (1, True)])
def test_no_console_oracle_rejects_each_independent_positive(count, fresh):
    with pytest.raises(AssertionError):
        no_console_oracle({'console_oracles': {'get_console_process_list_count': count,
            'get_console_process_list_error': 6, 'fresh_conout_opened': fresh, 'fresh_conout_error': 6, 'no_console': True}})


def test_graph_bootstrap_restores_private_environment_and_waits_for_inspection():
    source = Path(__file__).with_name('windows_launch_graph_contract.ps1').read_text()
    registration = source.index("Get-NexusFixtureRegistrationCommand 'graph-public-start' -ConsoleWitness")
    restore = source.index('[Environment]::SetEnvironmentVariable(`$name,[string]`$values[`$name]')
    public = source.index('scripts\\Start-WorkflowyNexusDaemon.ps1', restore)
    assert registration < restore < public
    assert '8765,8766' in source[restore:public]
    assert '.inspected' in source and '.go' in source


@pytest.mark.parametrize('fault', ['lost-rich', 'duplicate-last-resort', 'debug-leak', 'lost-warning', 'lost-counter'])
def test_graph_diagnostic_oracle_rejects_missing_and_extra_routes(tmp_path, fault):
    synthetic_graph(tmp_path)
    if fault == 'lost-counter':
        path = tmp_path / 'diagnostics-10.json'; row = json.loads(path.read_text())
        row['sample']['sources']['fixture.graph.policy']['cut']['seen'] = 0
        path.write_text(json.dumps(row))
    else:
        path = tmp_path / 'canonical-10.bin';data = path.read_bytes()
        if fault == 'debug-leak': data += b'U02-GRAPH-DEBUG\n'
        elif fault == 'duplicate-last-resort': data += DIAGNOSTICS['last_resort']
        else: data = data.replace(DIAGNOSTICS['rich' if fault == 'lost-rich' else 'warning'], b'')
        path.write_bytes(data)
    with pytest.raises(AssertionError):
        verify_graph(tmp_path)


def test_parsed_tool_result_keeps_dataclass_content_and_metadata():
    from dataclasses import dataclass
    from types import SimpleNamespace
    @dataclass
    class Reply:
        is_error: bool
        structured_content: dict
        meta: dict
        content: list
    block = SimpleNamespace(model_dump=lambda **kwargs: {'type': 'text', 'text': 'real reply'})
    value = Reply(False, {'pid': 10}, {'identity': 'fixture'}, [block])
    assert not hasattr(value, 'model_dump')
    assert tool_result(value) == {'is_error': False, 'structured_content': {'pid': 10},
        'meta': {'identity': 'fixture'}, 'content': [{'type': 'text', 'text': 'real reply'}]}


@pytest.mark.parametrize('fault', [None, 'lost-byte', 'wrong-file', 'wrong-crt', 'changed-mode', 'short-write'])
def test_second_crt_oracle_distinguishes_actual_tables_and_exact_bytes(tmp_path, fault):
    synthetic_graph(tmp_path, 'crt')
    if fault:
        path = tmp_path / 'crt-10.json'; rows = json.loads(path.read_text())
        if fault == 'lost-byte':
            raw_path = tmp_path / 'canonical-10.bin'
            raw_path.write_bytes(raw_path.read_bytes().replace(bytes.fromhex(rows[0]['payload_hex']), b''))
        elif fault == 'wrong-file': rows[0]['file']['file_id_hex'] = 'other'
        elif fault == 'wrong-crt': rows[0]['library'] = 'fake'
        elif fault == 'changed-mode': rows[0]['mode_and_table_unchanged'] = False
        else: rows[0]['actual_bytes'] -= 1
        path.write_text(json.dumps(rows))
        with pytest.raises(AssertionError):
            verify_graph(tmp_path)
    else:
        assert len(verify_graph(tmp_path)['crt_rows']) == 4


# @beacon[
#   id=windows-launch-graph@native-caller-progress,
#   role=test_windows_native_caller_holds_and_console_plants: independent public-path and sensitive native proofs,
#   slice_labels=nexus-loading-flow,mci-harness,
#   kind=ast,
#   comment=Separately selects unchanged public Start native-shim stopped-original graphs contained console plants or an affected two-CRT extension; retains real object comparisons primitive console oracles exact diagnostics and native bytes accepted fixture drain and actual interpreter exit without replaying older delivered cells.,
# ]
@pytest.mark.parametrize('case', ['hold-start', 'hold-shim', 'plants', 'crt'])
def test_windows_native_caller_holds_and_console_plants(case):
    from windows_fixture import run_controller, scratch_root, windows_path
    native, source = os.environ.get('NEXUS_RESTART_NATIVE_PYTHON'), os.environ.get('NEXUS_RESTART_SOURCE_ROOT')
    if not (native and source and shutil.which('pwsh.exe')):
        pytest.skip('explicit native Windows dependency/source inputs unavailable')
    scratch = scratch_root('NEXUS_RESTART_TEST_SCRATCH') / ('graph-' + case + '-' + uuid4().hex)
    run_controller(Path(__file__).with_name('windows_launch_exit_contract.ps1'), scratch,
        ['-SourceRoot', source, '-NativePython', native, '-Scratch', windows_path(scratch),
         '-Mode', 'graph', '-GraphCase', case], budget=360)
    out = (scratch / 'controller.stdout.log').read_text(encoding='utf-8-sig', errors='replace')
    err = (scratch / 'controller.stderr.log').read_text(encoding='utf-8-sig', errors='replace')
    assert (scratch / 'exit-code.txt').read_text().strip() == '0', out + err + str(scratch)
    oracle = verify_graph(scratch)
    (scratch / 'independent-graph-oracle.json').write_text(json.dumps(oracle, indent=2))
    print(f'Actual native graph evidence: {scratch}')
