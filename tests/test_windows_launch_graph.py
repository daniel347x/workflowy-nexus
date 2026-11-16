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


NATIVE_WRITER_ROWS = (
    ('crt-write-fd1', b'U02-NW-CRT-WRITE-fd1\xfe', 'stdout', True, None),
    ('crt-write-fd2', b'U02-NW-CRT-WRITE-fd2\xfe', 'stderr', True, None),
    ('printf-line-stdout', b'U02-NW-CRT-PRINTF-LINE\r\n', 'stdout', True, b'U02-NW-CRT-PRINTF-LINE\n'),
    ('buffered-interleave-fd2', b'U02-NW-CRT-BUFFERED-INTERLEAVE-fd2\xfe', 'stderr', True, None),
    ('buffered-flush', b'U02-NW-CRT-BUFFERED-PAYLOAD', 'stdout', True, None),
    ('cpp-cout', b'U02-NW-CPP-COUT\r\n', 'stdout', True, b'U02-NW-CPP-COUT\n'),
    ('cpp-cerr', b'U02-NW-CPP-CERR\r\n', 'stderr', True, b'U02-NW-CPP-CERR\n'),
    ('ext-managed-stdout', b'U02-NW-EXT-STDOUT:route\n', 'stdout', False, None),
    ('ext-managed-stderr', b'U02-NW-EXT-STDERR:route\n', 'stderr', False, None),
    ('ext-crt-write-fd1', b'U02-NW-EXT-CRT-fd1::tail', 'stdout', True, None),
    ('ext-crt-write-fd2', b'U02-NW-EXT-CRT-fd2::tail', 'stderr', True, None))


def synthetic_native_writers(root):
    """Model only: mirrors the saved native-writer evidence shapes."""
    import hashlib as _hash
    synthetic_graph(root, 'native-writers')
    late_marker = b'U02-EXIT-LATE:10\n'
    base = (root / 'canonical-10.bin').read_bytes()
    before, after = base.split(late_marker, 1)
    py_atexit = b'U02-NW-EXT-PY-ATEXIT::tail'
    dll_atexit = b'U02-NW-EXT-DLL-ATEXIT::tail'
    cpp_detach = b'U02-NW-CPP-DETACH-WRITER\r\n'
    payloads = [row[1] for row in NATIVE_WRITER_ROWS] + [dll_atexit, cpp_detach]
    data = before + late_marker + py_atexit + after + b''.join(payloads)
    (root / 'canonical-10.bin').write_bytes(data)
    rows = []
    for name, payload, channel, through_crt, submitted in NATIVE_WRITER_ROWS:
        row = {'name': name, 'channel': channel, 'through_crt': through_crt,
               'submitted_hex': (submitted if submitted else payload).hex(),
               'expected_file_hex': payload.hex(), 'text_mode_applied': bool(submitted),
               'start': None, 'end': None, 'result': len(payload)}
        if name == 'buffered-flush':
            row.update(arrived_only_at_flush=True, size_before_call=100, size_after_call=100)
        if name in {'crt-write-fd1', 'crt-write-fd2', 'ext-crt-write-fd1'}:
            row['file_id_hex'] = 'file'
        rows.append(row)
    rows.append({'name': 'ext-arm-py-atexit', 'channel': None, 'submitted_hex': '', 'expected_file_hex': '',
        'after_late_marker': True, 'start': None, 'end': None})
    rows.append({'name': 'ext-arm-dll-atexit', 'channel': None, 'submitted_hex': '', 'expected_file_hex': '',
        'after_late_marker': True, 'start': None, 'end': None})
    rows.append({'name': 'cpp-detach-plan', 'channel': 'stdout',
        'submitted_hex': b'U02-NW-CPP-DETACH-WRITER\n'.hex(), 'expected_file_hex': cpp_detach.hex(),
        'text_mode_applied': True, 'through_crt': True, 'after_late_marker': True, 'start': None, 'end': None})
    digest = _hash.sha256(b'model-binary').hexdigest()
    (root / 'native-writers-10.json').write_text(json.dumps({'pid': 10,
        'modules': {'dll': {'path': 'C:\\model\\NativeWriters.dll', 'sha256': digest, 'fmode': 0x4000,
                            'imported_dlls': ['KERNEL32.dll']},
                    'extension': {'path': 'C:\\model\\u02_native_ext.pyd', 'sha256': digest,
                                  'imported_dlls': ['python313.dll', 'KERNEL32.dll']}},
        'rows': rows, 'build_manifest': {'NativeWriters.dll': digest, 'u02_native_ext.pyd': digest},
        'scope': 'portable model, not native evidence'}))
    (root / 'native-writers-build.json').write_text(json.dumps({'schema': 1, 'controller_pid': 2,
        'artifacts': {'NativeWriters.dll': {'sha256': digest}, 'u02_native_ext.pyd': {'sha256': digest}},
        'static_crt': '/MT; no CRT DLL import expected'}))


def test_native_writers_oracle_requires_whole_private_static_crt_matrix(tmp_path):
    synthetic_native_writers(tmp_path)
    result = verify_graph(tmp_path)['native_writers']
    assert len(result['native_writer_rows']) == 14
    assert result['modules']['dll']['fmode'] == 0x4000


@pytest.mark.parametrize('fault', ['lost-byte', 'wrong-file-id', 'translated-mismatch', 'binary-drift',
    'crt-import', 'early-buffered', 'lost-atexit', 'detach-before-late', 'raw-lf-in-crt-row'])
def test_native_writers_oracle_rejects_independent_corruptions(tmp_path, fault):
    synthetic_native_writers(tmp_path)
    evidence_path = tmp_path / 'native-writers-10.json'
    evidence = json.loads(evidence_path.read_text())
    if fault == 'lost-byte':
        path = tmp_path / 'canonical-10.bin'
        path.write_bytes(path.read_bytes().replace(b'U02-NW-CRT-WRITE-fd1\xfe', b''))
    elif fault == 'wrong-file-id':
        next(row for row in evidence['rows'] if row['name'] == 'crt-write-fd1')['file_id_hex'] = 'other'
    elif fault == 'translated-mismatch':
        next(row for row in evidence['rows'] if row['name'] == 'ext-managed-stdout')['expected_file_hex'] = \
            b'U02-NW-EXT-STDOUT:route\r\n'.hex()
    elif fault == 'binary-drift':
        evidence['modules']['dll']['sha256'] = '0' * 64
    elif fault == 'crt-import':
        evidence['modules']['dll']['imported_dlls'].append('ucrtbase.dll')
    elif fault == 'early-buffered':
        next(row for row in evidence['rows'] if row['name'] == 'buffered-flush')['size_after_call'] = 101
    elif fault == 'lost-atexit':
        path = tmp_path / 'canonical-10.bin'
        path.write_bytes(path.read_bytes().replace(b'U02-NW-EXT-DLL-ATEXIT::tail', b''))
    elif fault == 'detach-before-late':
        path = tmp_path / 'canonical-10.bin'
        data = path.read_bytes()
        marker = b'U02-NW-CPP-DETACH-WRITER\r\n'
        data = data.replace(marker, b'')
        head, tail = data.split(b'U02-EXIT-LATE:10\n', 1)
        path.write_bytes(head + marker + b'U02-EXIT-LATE:10\n' + tail)
    else:
        next(row for row in evidence['rows'] if row['name'] == 'printf-line-stdout')['expected_file_hex'] = \
            b'U02-NW-CRT-PRINTF-LINE\n'.hex()
    evidence_path.write_text(json.dumps(evidence))
    with pytest.raises(AssertionError):
        verify_graph(tmp_path)


def test_pe_import_table_uses_section_raw_file_pointers(tmp_path):
    """A tiny PE32+ image proves RVA-to-file mapping, not native execution."""
    import struct
    from windows_launch_graph_fixture import _pe_imported_dlls
    raw = bytearray(0x400)
    pe = 0x80
    struct.pack_into('<I', raw, 0x3c, pe)
    raw[pe:pe + 4] = b'PE\0\0'
    struct.pack_into('<H', raw, pe + 4, 0x8664)
    struct.pack_into('<H', raw, pe + 6, 1)
    struct.pack_into('<H', raw, pe + 20, 240)
    optional = pe + 24
    struct.pack_into('<H', raw, optional, 0x20b)
    struct.pack_into('<II', raw, optional + 120, 0x200, 60)
    section = optional + 240
    raw[section:section + 6] = b'.rdata'
    struct.pack_into('<IIII', raw, section + 8, 0x100, 0x200, 0x100, 0x300)
    struct.pack_into('<IIIII', raw, 0x300, 1, 0, 0, 0x240, 0)
    struct.pack_into('<IIIII', raw, 0x314, 1, 0, 0, 0x250, 0)
    raw[0x340:0x34d] = b'KERNEL32.dll\0'
    raw[0x350:0x35e] = b'python313.dll\0'
    path = tmp_path / 'model.dll'
    path.write_bytes(raw)
    assert _pe_imported_dlls(path) == ['KERNEL32.dll', 'python313.dll']


def test_native_writer_build_is_contained_and_pins_the_loaded_images():
    source = Path(__file__).with_name('windows_launch_graph_contract.ps1').read_text()
    block = source[source.index("if($GraphCase -eq 'native-writers')"):source.index("if($GraphCase -eq 'hold-start')")]
    assert "Start-NexusHiddenFixtureProcess -Executable $env:ComSpec" in block
    assert "Wait-NexusHiddenFixtureProcess $buildRecord $Scratch" in block
    assert '& cmd.exe /c $chain' not in block
    assert 'Write-NexusFixtureArtifact $loaded "native-writers-binary-before-execution"' in block


# @beacon[
#   id=windows-launch-graph@native-caller-progress,
#   role=test_windows_native_caller_holds_and_console_plants: independent public-path and sensitive native proofs,
#   slice_labels=nexus-loading-flow,mci-harness,
#   kind=ast,
#   comment=Separately selects unchanged public Start native-shim stopped-original graphs contained console plants an affected two-CRT extension or the private static-CRT C++ extension writer matrix; retains real object comparisons primitive console oracles exact diagnostics and native bytes accepted fixture drain and actual interpreter exit without replaying older delivered cells.,
# ]
@pytest.mark.parametrize('case', ['hold-start', 'hold-shim', 'plants', 'crt', 'native-writers'])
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


# ---------------------------------------------------------------------------
# Loaded-image reachability dispositions (A2 Leg 2): every image of the actual
# serving interpreter's recorded loaded set, pinned from its own PE bytes.


def write_model_pe(path, static=(), delay=(), name_strings=b''):
    """Tiny PE32+ model image with static and delay-load import tables.

    The delay descriptors use the compact 32-byte RVA form modern linkers
    emit; the stride check in the fixture reader validates the layout.
    """
    import struct
    raw = bytearray(0x800)
    pe = 0x80
    struct.pack_into('<I', raw, 0x3c, pe)
    raw[pe:pe + 4] = b'PE\0\0'
    struct.pack_into('<H', raw, pe + 4, 0x8664)
    struct.pack_into('<H', raw, pe + 6, 1)
    struct.pack_into('<H', raw, pe + 20, 240)
    optional = pe + 24
    struct.pack_into('<H', raw, optional, 0x20b)
    struct.pack_into('<Q', raw, optional + 24, 0x180000000)
    section = optional + 240
    raw[section:section + 6] = b'.rdata'
    # one .rdata section: RVA 0x200..0x400 maps to file 0x400..0x600
    struct.pack_into('<IIII', raw, section + 8, 0x200, 0x200, 0x200, 0x400)
    static_rva, delay_rva = 0x200, 0x280
    if static:
        struct.pack_into('<II', raw, optional + 120, static_rva, 20 * (len(static) + 1))
    if delay:
        struct.pack_into('<II', raw, optional + 120 + 12 * 8, delay_rva, 32 * (len(delay) + 1))
    cursor = 0x500  # strings/thunks: clear of both descriptor tables

    def put(data):
        nonlocal cursor
        offset = cursor
        raw[offset:offset + len(data)] = data
        cursor += len(data)
        return offset

    def rva_of(offset):
        return 0x200 + (offset - 0x400)

    def import_table(entries, base_offset, descriptor_size):
        offset = base_offset
        for dll, functions in entries:
            name = put(dll.encode('ascii') + b'\0')
            hints = [put(b'\0\0' + function.encode('ascii') + b'\0') for function in functions]
            thunk = put(b''.join(struct.pack('<Q', rva_of(hint)) for hint in hints) + b'\0' * 8)
            if descriptor_size == 20:
                struct.pack_into('<IIIII', raw, offset, rva_of(thunk), 0, 0, rva_of(name), rva_of(thunk))
            else:  # ImgDelayDescr, dlattrRva form
                struct.pack_into('<IIIIIIII', raw, offset, 1, rva_of(name), 0,
                                 rva_of(thunk), rva_of(thunk), 0, 0, 0)
            offset += descriptor_size
        raw[offset:offset + descriptor_size] = b'\0' * descriptor_size

    if static:
        import_table(static, 0x400, 20)
    if delay:
        import_table(delay, 0x480, 32)
    if name_strings:
        put(name_strings)
    Path(path).write_bytes(raw)
    return raw


def synthetic_loaded_image_record(outer):
    """Model only: a saved disposition record with every route class present,
    including a delay-load console import the 837751b DLL-name view misses.
    The record root and its peer trees mirror the real layout: base, borrowed
    site and windows trees live OUTSIDE the record scratch."""
    root = outer / 'record'
    windows, base, site = outer / 'windows', outer / 'base', outer / 'borrowed'
    venv_site = root / 'deployments' / 'venv' / 'Lib' / 'site-packages'
    for folder in (windows, base, site, root / 'source', venv_site):
        folder.mkdir(parents=True, exist_ok=True)
    venv_site.joinpath('00-model.pth').write_text(f'import site; site.addsitedir("{site}")\n')
    images = {
        'fixture-dll': root / 'NativeWriters.dll',
        'fixture-ext': root / 'u02_native_ext.pyd',
        'interpreter': base / 'python313.dll',
        'crt-image': base / 'VCRUNTIME140.dll',
        'no-crt': base / 'python3.DLL',
        'rust-delay': site / '_rust_model.pyd',
        'os-provider': windows / 'KERNEL32.DLL',
        'os-impl': windows / 'KERNELBASE.dll',
        'os-crt': windows / 'ucrtbase.dll',
    }
    write_model_pe(images['fixture-dll'],
                   static=[('KERNEL32.dll', ['WriteConsoleW', 'CreateFileW'])], name_strings=b'WriteConsole')
    write_model_pe(images['fixture-ext'],
                   static=[('python313.dll', ['PySys_WriteStdout']), ('KERNEL32.dll', ['WriteConsoleW'])],
                   name_strings=b'WriteConsole')
    write_model_pe(images['interpreter'],
                   static=[('KERNEL32.dll', ['WriteConsoleW', 'WriteConsoleA', 'GetConsoleMode']),
                           ('VCRUNTIME140.dll', ['memcpy'])],
                   name_strings=b'_WindowsConsoleIO\0CONOUT$\0')
    write_model_pe(images['crt-image'], static=[('api-ms-win-crt-heap-l1-1-0.dll', ['malloc'])])
    write_model_pe(images['no-crt'], static=[('python313.dll', ['PyBytes_Type'])])
    # The console import lives only in the DELAY table: invisible to the
    # 837751b DLL-name-only reader, caught by the Leg 2 verifier.
    write_model_pe(images['rust-delay'],
                   delay=[('KERNEL32.dll', ['WriteConsoleW']), ('VCRUNTIME140.dll', ['memcpy'])],
                   name_strings=b'WriteConsole')
    write_model_pe(images['os-provider'],
                   static=[('api-ms-win-core-console-l1-1-0.dll', ['WriteConsoleA', 'WriteConsoleW', 'AllocConsole']),
                           ('api-ms-win-core-console-l1-2-0.dll', ['AttachConsole', 'FreeConsole'])],
                   name_strings=b'AllocConsole\0AttachConsole\0')
    write_model_pe(images['os-impl'], name_strings=b'AllocConsole\0WriteConsole\0')
    write_model_pe(images['os-crt'],
                   static=[('api-ms-win-core-console-l1-1-0.dll', ['WriteConsoleW'])],
                   name_strings=b'WriteConsole')
    oracle = {'get_console_process_list_count': 0, 'get_console_process_list_error': 6,
              'fresh_conout_opened': False, 'fresh_conout_error': 6, 'no_console': True}
    std_handles = {fd: {'value': 780 + index, 'file_type': 1, 'console_mode': None}
                   for index, fd in enumerate(('stdin', 'stdout', 'stderr'))}
    std_handles['stdin']['file_type'] = 2
    ucrt = [{'fd': fd, 'value': 780 + index, 'file_type': 1, 'console_mode': None}
            for index, fd in enumerate(range(3))]
    paths = [str(path) for path in images.values()]
    shas = {key: hashlib.sha256(path.read_bytes()).hexdigest() for key, path in images.items()}
    earliest = paths[:4]

    def census(stage, module_paths):
        return {'schema': 1, 'stage': stage, 'pid': 10, 'python': 'model',
                'executable': str(root / 'deployments' / 'venv' / 'Scripts' / 'python.exe'),
                'base_executable': str(base / 'python.exe'),
                'sys_path': [str(root / 'source'), str(base)],
                'std_handles': std_handles, 'ucrt_descriptors': ucrt, 'console_oracles': oracle,
                'pyrepl_console_imported': False,
                'streams': {'stdout': {'type': 'workflowy_mcp.daemon_output._RoutedText'}},
                'modules': [{'path': path, 'size': 2048, 'sha256': shas[key]}
                            for key, path in zip(images, module_paths)]}

    (root / 'output-census-10-000-earliest-file-graph.json').write_text(
        json.dumps(census('earliest', earliest)))
    (root / 'output-census-10-001-graph-progress.json').write_text(
        json.dumps(census('progress', paths)))
    (root / 'source-manifest.json').write_text(json.dumps(
        {'schema': 1, 'source_root': str(root / 'source'), 'commit': 'model', 'tree_hash': 'model'}))
    (root / 'native-writers-10.json').write_text(json.dumps(
        {'pid': 10, 'build_manifest': {'NativeWriters.dll': shas['fixture-dll'],
                                       'u02_native_ext.pyd': shas['fixture-ext']},
         'rows': [{'name': 'crt-write-fd1', 'channel': 'stdout', 'file_id_hex': 'file'}],
         'scope': 'portable model, not native evidence'}))
    provider = ['api-ms-win-core-console-l1-1-0.dll!AllocConsole',
                'api-ms-win-core-console-l1-1-0.dll!WriteConsoleA',
                'api-ms-win-core-console-l1-1-0.dll!WriteConsoleW',
                'api-ms-win-core-console-l1-2-0.dll!AttachConsole',
                'api-ms-win-core-console-l1-2-0.dll!FreeConsole']
    pinned = {
        str(images['fixture-dll']): {'tree': 'fixture-record', 'sha256': shas['fixture-dll'],
            'route': 'console-api-import', 'console_imports': ['KERNEL32.dll!WriteConsoleW'],
            'name_hits': ['WriteConsole'], 'evidence': 'static-crt-console-init-behaviourally-proven'},
        str(images['fixture-ext']): {'tree': 'fixture-record', 'sha256': shas['fixture-ext'],
            'route': 'console-api-import', 'console_imports': ['KERNEL32.dll!WriteConsoleW'],
            'name_hits': ['WriteConsole'], 'evidence': 'static-crt-console-init-behaviourally-proven'},
        str(images['interpreter']): {'tree': 'allowed-base', 'sha256': shas['interpreter'],
            'route': 'console-api-import',
            'console_imports': ['KERNEL32.dll!WriteConsoleA', 'KERNEL32.dll!WriteConsoleW'],
            'name_hits': ['CONOUT$', 'WriteConsole', '_WindowsConsoleIO'],
            'evidence': 'interpreter-console-io-needs-console-handle'},
        str(images['crt-image']): {'tree': 'allowed-base', 'sha256': shas['crt-image'],
            'route': 'shared-crt-image'},
        str(images['no-crt']): {'tree': 'allowed-base', 'sha256': shas['no-crt'],
            'route': 'no-dynamic-crt'},
        str(images['rust-delay']): {'tree': 'venv-site-packages', 'sha256': shas['rust-delay'],
            'route': 'console-api-import', 'console_imports': ['KERNEL32.dll!WriteConsoleW'],
            'name_hits': ['WriteConsole'], 'evidence': 'terminal-gated-write-needs-console-handle'},
        str(images['os-provider']): {'tree': 'windows-system', 'sha256': shas['os-provider'],
            'route': 'console-api-import', 'console_imports': provider,
            'name_hits': ['AllocConsole', 'AttachConsole', 'WriteConsole'],
            'evidence': 'os-console-api-provider'},
        str(images['os-impl']): {'tree': 'windows-system', 'sha256': shas['os-impl'],
            'route': 'console-api-name', 'console_imports': [],
            'name_hits': ['AllocConsole', 'WriteConsole'], 'evidence': 'os-console-api-provider'},
        str(images['os-crt']): {'tree': 'windows-system', 'sha256': shas['os-crt'],
            'route': 'console-api-import',
            'console_imports': ['api-ms-win-core-console-l1-1-0.dll!WriteConsoleW'],
            'name_hits': ['WriteConsole'], 'evidence': 'shared-crt-console-stdio-needs-console-fd'},
    }
    return root, pinned, windows


def test_loaded_image_disposition_oracle_accepts_model_record(tmp_path):
    from windows_launch_graph_fixture import verify_loaded_image_dispositions
    root, pinned, windows = synthetic_loaded_image_record(tmp_path)
    result = verify_loaded_image_dispositions(root, pinned, windows_root=windows)
    assert result['label'] == 'source-overlay' and result['images'] == 9
    assert result['counts'] == {'console-api-import': 6, 'console-api-name': 1,
                                'no-dynamic-crt': 1, 'shared-crt-image': 1}
    # The model OS images are not byte-drifted: no drift labels anywhere.
    assert not result['os_serviced_images']
    console_names = {row['name'] for row in result['console_route_images']}
    assert console_names == {'NativeWriters.dll', 'u02_native_ext.pyd', 'python313.dll',
                             '_rust_model.pyd', 'KERNEL32.DLL', 'KERNELBASE.dll', 'ucrtbase.dll'}


@pytest.mark.parametrize('fault', ['dropped-image', 'hash-mismatch',
    'console-importer-without-disposition', 'second-dynamic-crt'])
def test_loaded_image_disposition_oracle_rejects_independent_corruptions(tmp_path, fault):
    from windows_launch_graph_fixture import verify_loaded_image_dispositions
    root, pinned, windows = synthetic_loaded_image_record(tmp_path)
    if fault == 'dropped-image':
        (tmp_path / 'base' / 'python3.DLL').unlink()
    elif fault == 'hash-mismatch':
        # Retained-tree image whose live bytes no longer match the record.
        path = tmp_path / 'base' / 'VCRUNTIME140.dll'
        path.write_bytes(path.read_bytes() + b'\0')
    elif fault == 'console-importer-without-disposition':
        # The 837751b DLL-name view classifies this image by its CRT import
        # only; the delay-table console import needs an explicit disposition.
        row = next(row for path, row in pinned.items() if path.endswith('_rust_model.pyd'))
        row.update(route='shared-dynamic-crt')
        row.pop('console_imports'), row.pop('name_hits'), row.pop('evidence')
    else:
        # A second, private copy of a dynamic CRT outside the recorded
        # provenance trees: a naive DLL-name verifier accepts it.
        site = tmp_path / 'borrowed'
        write_model_pe(site / 'ucrtbase.dll', static=[('api-ms-win-crt-heap-l1-1-0.dll', ['malloc'])])
        digest = hashlib.sha256((site / 'ucrtbase.dll').read_bytes()).hexdigest()
        census_path = root / 'output-census-10-001-graph-progress.json'
        census = json.loads(census_path.read_text())
        census['modules'].append({'path': str(site / 'ucrtbase.dll'), 'size': 2048, 'sha256': digest})
        census_path.write_text(json.dumps(census))
        pinned[str(site / 'ucrtbase.dll')] = {'tree': 'venv-site-packages',
            'sha256': digest, 'route': 'shared-crt-image'}
    with pytest.raises(AssertionError):
        verify_loaded_image_dispositions(root, pinned, windows_root=windows)


PINNED_LOADED_IMAGE_DISPOSITIONS = {
    "C:\\Users\\danie\\AppData\\Local\\workflowy-nexus\\python\\3.13.7\\DLLs\\_asyncio.pyd": {'tree': 'allowed-base', 'sha256': 'ac622f8deda2967cf9c228d99542cdf2431bb5679f338ca04bf462d5ca871706', 'route': 'shared-dynamic-crt'},
    "C:\\Users\\danie\\AppData\\Local\\workflowy-nexus\\python\\3.13.7\\DLLs\\_bz2.pyd": {'tree': 'allowed-base', 'sha256': '87bb71348de75dd255008423305f7e08bd25a7d1592b125b38d885c24eaaa9d6', 'route': 'shared-dynamic-crt'},
    "C:\\Users\\danie\\AppData\\Local\\workflowy-nexus\\python\\3.13.7\\DLLs\\_ctypes.pyd": {'tree': 'allowed-base', 'sha256': 'cef00f1e1ce2f9315a5f10bbefa753f1011afc5cba3a52cfa547a485309f37aa', 'route': 'shared-dynamic-crt'},
    "C:\\Users\\danie\\AppData\\Local\\workflowy-nexus\\python\\3.13.7\\DLLs\\_decimal.pyd": {'tree': 'allowed-base', 'sha256': 'edceda50d5bd496c73b11287d3187d7432c79e142e7c0af25685fbcb5326454f', 'route': 'shared-dynamic-crt'},
    "C:\\Users\\danie\\AppData\\Local\\workflowy-nexus\\python\\3.13.7\\DLLs\\_hashlib.pyd": {'tree': 'allowed-base', 'sha256': 'b27ae4f0e2180b4e9bf70198d783b2e5d08b19aee336dcf1d0acebb777beb6bd', 'route': 'shared-dynamic-crt'},
    "C:\\Users\\danie\\AppData\\Local\\workflowy-nexus\\python\\3.13.7\\DLLs\\_lzma.pyd": {'tree': 'allowed-base', 'sha256': 'bbffb51c5e632ffc96d4d4caf6b56b5d6c83e04f8a1db3f731b1ac7aa70ce725', 'route': 'shared-dynamic-crt'},
    "C:\\Users\\danie\\AppData\\Local\\workflowy-nexus\\python\\3.13.7\\DLLs\\_multiprocessing.pyd": {'tree': 'allowed-base', 'sha256': '43ff5156dc0276fcc2783dbdbf808477b84cdce425bc9ae9386e84da2e2caee9', 'route': 'shared-dynamic-crt'},
    "C:\\Users\\danie\\AppData\\Local\\workflowy-nexus\\python\\3.13.7\\DLLs\\_overlapped.pyd": {'tree': 'allowed-base', 'sha256': '2223f814345126051513d2c9772123970d9c35a2aab08a633b19edc681608464', 'route': 'shared-dynamic-crt'},
    "C:\\Users\\danie\\AppData\\Local\\workflowy-nexus\\python\\3.13.7\\DLLs\\_queue.pyd": {'tree': 'allowed-base', 'sha256': 'efb4895b317579e2949ea2c719871bbcb0025031f85d2a376f766b9716d7ee49', 'route': 'shared-dynamic-crt'},
    "C:\\Users\\danie\\AppData\\Local\\workflowy-nexus\\python\\3.13.7\\DLLs\\_socket.pyd": {'tree': 'allowed-base', 'sha256': '6b1b4fa52081bd7f8d991cba614b3ba583bf01a371e1e2e24b139e70b35b937c', 'route': 'shared-dynamic-crt'},
    "C:\\Users\\danie\\AppData\\Local\\workflowy-nexus\\python\\3.13.7\\DLLs\\_sqlite3.pyd": {'tree': 'allowed-base', 'sha256': 'b20dea32b0d19b1ef4c6cbc1295fc0e6edf3648f1085a289feebe9daea898234', 'route': 'shared-dynamic-crt'},
    "C:\\Users\\danie\\AppData\\Local\\workflowy-nexus\\python\\3.13.7\\DLLs\\_ssl.pyd": {'tree': 'allowed-base', 'sha256': '1be4251b30308e653e922583a830fbb0d0c11ba24ac7d9e87a754fd4ec8e2f1a', 'route': 'shared-dynamic-crt'},
    "C:\\Users\\danie\\AppData\\Local\\workflowy-nexus\\python\\3.13.7\\DLLs\\_uuid.pyd": {'tree': 'allowed-base', 'sha256': '9de07b43c832632dd3dedb51ea8e98bf8bde50625f276b4c2a7d0565bdd57b31', 'route': 'shared-dynamic-crt'},
    "C:\\Users\\danie\\AppData\\Local\\workflowy-nexus\\python\\3.13.7\\DLLs\\_wmi.pyd": {'tree': 'allowed-base', 'sha256': '49156c9f5f4cf3f048a5055dada9ce84ea3f0e3867fe1a23c4dd640fb082e0b8', 'route': 'shared-dynamic-crt'},
    "C:\\Users\\danie\\AppData\\Local\\workflowy-nexus\\python\\3.13.7\\DLLs\\_zoneinfo.pyd": {'tree': 'allowed-base', 'sha256': '65eb68571faa9ac84eb25491c264f20c85940e8d3454f4fb9864714d5e6d01b0', 'route': 'shared-dynamic-crt'},
    "C:\\Users\\danie\\AppData\\Local\\workflowy-nexus\\python\\3.13.7\\DLLs\\libcrypto-3-x64.dll": {'tree': 'allowed-base', 'sha256': '90b65ca12327f0f6403aea772c9a4d4a3a32e7eccfd08ae2c659432f40beaa53', 'route': 'shared-dynamic-crt'},
    "C:\\Users\\danie\\AppData\\Local\\workflowy-nexus\\python\\3.13.7\\DLLs\\libffi-8.dll": {'tree': 'allowed-base', 'sha256': '79928806a15c067e27f0f5fc8ab25ca775da8b6d4a1c2b6533877991fa78231a', 'route': 'shared-dynamic-crt'},
    "C:\\Users\\danie\\AppData\\Local\\workflowy-nexus\\python\\3.13.7\\DLLs\\libssl-3-x64.dll": {'tree': 'allowed-base', 'sha256': 'cf9c1e56f8bd31c234220b0026db170c68aaa2984d5468a2ffdb865f2ec6bb40', 'route': 'shared-dynamic-crt'},
    "C:\\Users\\danie\\AppData\\Local\\workflowy-nexus\\python\\3.13.7\\python.exe": {'tree': 'allowed-base', 'sha256': 'b20c54ca28d15b4254105a31a09615e3e1fc6f5f41f76553b9627b5df57b3d44', 'route': 'shared-dynamic-crt'},
    "C:\\Users\\danie\\AppData\\Local\\workflowy-nexus\\python\\3.13.7\\python3.DLL": {'tree': 'allowed-base', 'sha256': 'd091d551a0258832ff7e5b0a9adba75b90be517ba352657117315e3e6f1451bd', 'route': 'no-dynamic-crt'},
    "C:\\Users\\danie\\AppData\\Local\\workflowy-nexus\\python\\3.13.7\\python313.dll": {'tree': 'allowed-base', 'sha256': '2a02a2d7f9736a57dd1b3bf33b9521dc73551b3f4d319795c7b97a2f5c1895b6', 'route': 'console-api-import', 'console_imports': ['KERNEL32.dll!WriteConsoleA', 'KERNEL32.dll!WriteConsoleW'], 'name_hits': ['CONOUT$', 'WriteConsole', '_WindowsConsoleIO'], 'evidence': 'interpreter-console-io-needs-console-handle'},
    "C:\\Users\\danie\\AppData\\Local\\workflowy-nexus\\python\\3.13.7\\DLLs\\select.pyd": {'tree': 'allowed-base', 'sha256': '918ff41ae3256a6e07c54767282018360a5163593850ee3c1fb2de8488349631', 'route': 'shared-dynamic-crt'},
    "C:\\Users\\danie\\AppData\\Local\\workflowy-nexus\\python\\3.13.7\\DLLs\\sqlite3.dll": {'tree': 'allowed-base', 'sha256': 'c079b736c2c55f1e83dc2f5cbf1cf90327483d0b0c9b2d27355ee699a387fc34', 'route': 'shared-dynamic-crt'},
    "C:\\Users\\danie\\AppData\\Local\\workflowy-nexus\\python\\3.13.7\\DLLs\\unicodedata.pyd": {'tree': 'allowed-base', 'sha256': '649f33d58df9ffcb10f4fd465f5e9ea62244bcb1e75cc790674770e9f14771af', 'route': 'shared-dynamic-crt'},
    "C:\\Users\\danie\\AppData\\Local\\workflowy-nexus\\python\\3.13.7\\VCRUNTIME140.dll": {'tree': 'allowed-base', 'sha256': 'f18b2e10bce61f9d9b721561c165c4d2486b30fc486d62d5a6e45ed76049c252', 'route': 'shared-crt-image'},
    "C:\\Users\\danie\\AppData\\Local\\workflowy-nexus\\python\\3.13.7\\VCRUNTIME140_1.dll": {'tree': 'allowed-base', 'sha256': 'fe4f518343d41037b301396397b19be2ecf6afecc2ab4b965fbf6579c092b8dd', 'route': 'shared-crt-image'},
    "C:\\tmp\\daemon-fixes\\C157-a2-qualification\\restart-scratch\\graph-native-writers-4a8ec1125c054989af6281122c2060d4\\NativeWriters.dll": {'tree': 'fixture-record', 'sha256': 'cfce497e95f1f55a5fbcab90010400088e81fa0dd5cdbeac12b0d610f5fbb0c9', 'route': 'console-api-import', 'console_imports': ['KERNEL32.dll!WriteConsoleW'], 'name_hits': ['WriteConsole'], 'evidence': 'static-crt-console-init-behaviourally-proven'},
    "C:\\tmp\\daemon-fixes\\C157-a2-qualification\\restart-scratch\\graph-native-writers-4a8ec1125c054989af6281122c2060d4\\u02_native_ext.pyd": {'tree': 'fixture-record', 'sha256': 'b7372cba77f8e9369dbbde3698d07160b84c81268e87b9a9f26be6dbd48c5909', 'route': 'console-api-import', 'console_imports': ['KERNEL32.dll!WriteConsoleW'], 'name_hits': ['WriteConsole'], 'evidence': 'static-crt-console-init-behaviourally-proven'},
    "C:\\tmp\\daemon-fixes\\C143-integrated-qualification\\native-semantic-body-fixed\\wsl-cb602c3add9741fe91cfa112747002f6\\deployments\\deploy\\d9a40a32dc6c175e4629e1197f215d99f1239c98\\venv\\Lib\\site-packages\\tree_sitter\\_binding.cp313-win_amd64.pyd": {'tree': 'venv-site-packages', 'sha256': 'd8efa5533a1c79cc404df3a0ff03d76626ad50d54b74d97e4cf6e30ab85bebe4', 'route': 'shared-dynamic-crt'},
    "C:\\tmp\\daemon-fixes\\C143-integrated-qualification\\native-semantic-body-fixed\\wsl-cb602c3add9741fe91cfa112747002f6\\deployments\\deploy\\d9a40a32dc6c175e4629e1197f215d99f1239c98\\venv\\Lib\\site-packages\\_cffi_backend.cp313-win_amd64.pyd": {'tree': 'venv-site-packages', 'sha256': '21b7160d4a6da9590794fdb38718982060b5c92d56fb0e441fc8b62ee789be8d', 'route': 'shared-dynamic-crt'},
    "C:\\tmp\\daemon-fixes\\C143-integrated-qualification\\native-semantic-body-fixed\\wsl-cb602c3add9741fe91cfa112747002f6\\deployments\\deploy\\d9a40a32dc6c175e4629e1197f215d99f1239c98\\venv\\Lib\\site-packages\\tree_sitter_language_pack\\_native.pyd": {'tree': 'venv-site-packages', 'sha256': 'c5b9c208f8d4e64b11c7b4d82196fb808e9eecb6114c274e36d74280ebf07767', 'route': 'console-api-import', 'console_imports': ['kernel32.dll!WriteConsoleW'], 'name_hits': ['WriteConsole'], 'evidence': 'terminal-gated-write-needs-console-handle'},
    "C:\\tmp\\daemon-fixes\\C143-integrated-qualification\\native-semantic-body-fixed\\wsl-cb602c3add9741fe91cfa112747002f6\\deployments\\deploy\\d9a40a32dc6c175e4629e1197f215d99f1239c98\\venv\\Lib\\site-packages\\pydantic_core\\_pydantic_core.cp313-win_amd64.pyd": {'tree': 'venv-site-packages', 'sha256': 'c9f3e057f95bf8796675cdd7fc7483ea0df577186f44683d11cb312cce65baf4', 'route': 'console-api-import', 'console_imports': ['KERNEL32.dll!WriteConsoleW'], 'name_hits': ['WriteConsole'], 'evidence': 'terminal-gated-write-needs-console-handle'},
    "C:\\tmp\\daemon-fixes\\C143-integrated-qualification\\native-semantic-body-fixed\\wsl-cb602c3add9741fe91cfa112747002f6\\deployments\\deploy\\d9a40a32dc6c175e4629e1197f215d99f1239c98\\venv\\Lib\\site-packages\\cryptography\\hazmat\\bindings\\_rust.pyd": {'tree': 'venv-site-packages', 'sha256': '1d4332a447cab13dec8e3a533ad579e0e562b79e40822c931f33769758fc7156', 'route': 'console-api-import', 'console_imports': ['KERNEL32.dll!WriteConsoleW'], 'name_hits': ['WriteConsole'], 'evidence': 'terminal-gated-write-needs-console-handle'},
    "C:\\tmp\\daemon-fixes\\C143-integrated-qualification\\native-semantic-body-fixed\\wsl-cb602c3add9741fe91cfa112747002f6\\deployments\\deploy\\d9a40a32dc6c175e4629e1197f215d99f1239c98\\venv\\Lib\\site-packages\\watchfiles\\_rust_notify.pyd": {'tree': 'venv-site-packages', 'sha256': 'ab938b663eb2ee6274a9aba9d3916f264ef4c01d1bad9c8fc829b19c634d5962', 'route': 'console-api-import', 'console_imports': ['kernel32.dll!WriteConsoleW'], 'name_hits': ['WriteConsole'], 'evidence': 'terminal-gated-write-needs-console-handle'},
    "C:\\tmp\\daemon-fixes\\C143-integrated-qualification\\native-semantic-body-fixed\\wsl-cb602c3add9741fe91cfa112747002f6\\deployments\\deploy\\d9a40a32dc6c175e4629e1197f215d99f1239c98\\venv\\Lib\\site-packages\\win32\\_win32sysloader.pyd": {'tree': 'venv-site-packages', 'sha256': 'edbf9272f4b04e1ca6d076e5e5c713a730e0c3899e42157bee5b32c3847c1e05', 'route': 'shared-dynamic-crt'},
    "C:\\tmp\\daemon-fixes\\C143-integrated-qualification\\native-semantic-body-fixed\\wsl-cb602c3add9741fe91cfa112747002f6\\deployments\\deploy\\d9a40a32dc6c175e4629e1197f215d99f1239c98\\venv\\Lib\\site-packages\\yaml\\_yaml.cp313-win_amd64.pyd": {'tree': 'venv-site-packages', 'sha256': '8a747bb4bb166b3caf53c5ee91931eb1317cc3ad617f18dcd12dd8c181ced226', 'route': 'shared-dynamic-crt'},
    "C:\\tmp\\daemon-fixes\\C143-integrated-qualification\\native-semantic-body-fixed\\wsl-cb602c3add9741fe91cfa112747002f6\\deployments\\deploy\\d9a40a32dc6c175e4629e1197f215d99f1239c98\\venv\\Lib\\site-packages\\pywin32_system32\\pywintypes313.dll": {'tree': 'venv-site-packages', 'sha256': 'ea82e185e0bed58485a8df23712b62224f5e486dbb84d946115cad17512065cb', 'route': 'shared-dynamic-crt'},
    "C:\\tmp\\daemon-fixes\\C143-integrated-qualification\\native-semantic-body-fixed\\wsl-cb602c3add9741fe91cfa112747002f6\\deployments\\deploy\\d9a40a32dc6c175e4629e1197f215d99f1239c98\\venv\\Lib\\site-packages\\websockets\\speedups.cp313-win_amd64.pyd": {'tree': 'venv-site-packages', 'sha256': '02f4b38f2a35f66fc05c107b38d843377c17fcc09e9d107501476fdc2178b777', 'route': 'shared-dynamic-crt'},
    "C:\\tmp\\daemon-fixes\\C143-integrated-qualification\\native-semantic-body-fixed\\wsl-cb602c3add9741fe91cfa112747002f6\\deployments\\deploy\\d9a40a32dc6c175e4629e1197f215d99f1239c98\\venv\\Lib\\site-packages\\win32\\win32api.pyd": {'tree': 'venv-site-packages', 'sha256': '040d6a9ce12555d2585f89dce2aa4e25265c27dfa827eb9cae4c922e12ec731c', 'route': 'shared-dynamic-crt'},
    "C:\\tmp\\daemon-fixes\\C143-integrated-qualification\\native-semantic-body-fixed\\wsl-cb602c3add9741fe91cfa112747002f6\\deployments\\deploy\\d9a40a32dc6c175e4629e1197f215d99f1239c98\\venv\\Lib\\site-packages\\win32\\win32job.pyd": {'tree': 'venv-site-packages', 'sha256': '4e5b18813e4fa5272b1c0440203bb1b4dbc15d9aaec43027779447a9da93195d', 'route': 'shared-dynamic-crt'},
    "C:\\WINDOWS\\System32\\ADVAPI32.dll": {'tree': 'windows-system', 'sha256': 'b864e1468a01a44f1901e03c05c1029e71655dd9abddd6d840bcfff5e7227d44', 'route': 'shared-dynamic-crt'},
    "C:\\WINDOWS\\SYSTEM32\\bcrypt.dll": {'tree': 'windows-system', 'sha256': 'd0fc7863d7b034da33f34dc82b96a8604572598a217668a43fc9eca3a8e2a8e1', 'route': 'no-dynamic-crt'},
    "C:\\WINDOWS\\System32\\bcryptprimitives.dll": {'tree': 'windows-system', 'sha256': 'f0dba794068893c9616b0b54bef1be8f904be89eb2cb09b575d3d7fb1b5000f8', 'route': 'no-dynamic-crt'},
    "C:\\WINDOWS\\System32\\combase.dll": {'tree': 'windows-system', 'sha256': '087f72ecc0c979a3b784ab319285ab64d053dfc0c274df5b28fd40cf204a234f', 'route': 'shared-dynamic-crt'},
    "C:\\WINDOWS\\System32\\CRYPT32.dll": {'tree': 'windows-system', 'sha256': '71da5f9806f7aaf9e081c1df28b13182d2643b7f3534173f868ba65287612bbb', 'route': 'shared-dynamic-crt'},
    "C:\\WINDOWS\\SYSTEM32\\CRYPTBASE.DLL": {'tree': 'windows-system', 'sha256': '09c2d3e0f1c3d86f4a69496acf6d0c0901715ee2f02f20afc10d6dc9e639b03f', 'route': 'no-dynamic-crt'},
    "C:\\WINDOWS\\System32\\GDI32.dll": {'tree': 'windows-system', 'sha256': '772c73e294a4c5f5e0d4146288af95287a85c074d3aee3fa9f320dc010d7dbfe', 'route': 'no-dynamic-crt'},
    "C:\\WINDOWS\\System32\\gdi32full.dll": {'tree': 'windows-system', 'sha256': '52de3e02898e9c0e243d08d5c51d54871e9bce90de883eff7df29a30fc8aeac9', 'route': 'shared-dynamic-crt'},
    "C:\\WINDOWS\\System32\\IMM32.DLL": {'tree': 'windows-system', 'sha256': '7e45f12c1c555e2407c5ca082bd925b34655278fde4dbfac53a0468cc1e77411', 'route': 'no-dynamic-crt'},
    "C:\\WINDOWS\\SYSTEM32\\IPHLPAPI.DLL": {'tree': 'windows-system', 'sha256': '8521026d021cc5193a7cd7c0256bd14c7ab39738d22c019e6d544b37deee12c0', 'route': 'shared-dynamic-crt'},
    "C:\\WINDOWS\\SYSTEM32\\kernel.appcore.dll": {'tree': 'windows-system', 'sha256': 'ed6d62f2555d260547cc94a5cdfe2a6fcb684f18b8e182f78f9e4de224321fc9', 'route': 'shared-dynamic-crt'},
    "C:\\WINDOWS\\System32\\KERNEL32.DLL": {'tree': 'windows-system', 'sha256': 'e132eba4166256e2f414b91fe7d5386590bc5ea8626aee5af9c9738383cf2ae1', 'route': 'console-api-import', 'console_imports': ['api-ms-win-core-console-l1-1-0.dll!AllocConsole', 'api-ms-win-core-console-l1-1-0.dll!WriteConsoleA', 'api-ms-win-core-console-l1-1-0.dll!WriteConsoleW', 'api-ms-win-core-console-l1-2-0.dll!AttachConsole', 'api-ms-win-core-console-l1-2-0.dll!FreeConsole', 'api-ms-win-core-console-l2-1-0.dll!WriteConsoleInputA', 'api-ms-win-core-console-l2-1-0.dll!WriteConsoleInputW', 'api-ms-win-core-console-l2-1-0.dll!WriteConsoleOutputA', 'api-ms-win-core-console-l2-1-0.dll!WriteConsoleOutputAttribute', 'api-ms-win-core-console-l2-1-0.dll!WriteConsoleOutputCharacterA', 'api-ms-win-core-console-l2-1-0.dll!WriteConsoleOutputCharacterW', 'api-ms-win-core-console-l2-1-0.dll!WriteConsoleOutputW'], 'name_hits': ['AllocConsole', 'AttachConsole', 'WriteConsole'], 'evidence': 'os-console-api-provider'},
    "C:\\WINDOWS\\System32\\KERNELBASE.dll": {'tree': 'windows-system', 'sha256': '5c29b73622ce0976e1ada566f31f2197ba0f8beaea89c3ec033366126172c3d0', 'route': 'console-api-name', 'console_imports': [], 'name_hits': ['AllocConsole', 'AttachConsole', 'WriteConsole'], 'evidence': 'os-console-api-provider'},
    "C:\\WINDOWS\\System32\\msvcp_win.dll": {'tree': 'windows-system', 'sha256': 'b9dacd83201e59bb74e5282d8f0dcc8c428525409b4bc458a39eb8d2a9373a9a', 'route': 'shared-crt-image'},
    "C:\\WINDOWS\\System32\\msvcrt.dll": {'tree': 'windows-system', 'sha256': 'fc1447db4e4814cbcb002179a8003a41f383fc417879f628727043cab8c25093', 'route': 'console-api-import', 'console_imports': ['api-ms-win-core-console-l1-1-0.dll!WriteConsoleW'], 'name_hits': ['WriteConsole'], 'evidence': 'shared-crt-console-stdio-needs-console-fd'},
    "C:\\WINDOWS\\system32\\mswsock.dll": {'tree': 'windows-system', 'sha256': 'b4b75a9e5bfaa236a06f78c96f9655529a83d80b6558a84fdd4128d5cf46381c', 'route': 'shared-dynamic-crt'},
    "C:\\WINDOWS\\SYSTEM32\\ntdll.dll": {'tree': 'windows-system', 'sha256': '651ac9041af8e6b5ebd331d53163244c0a27d36d1433f0f15cac1f28c5f2e82c', 'route': 'no-dynamic-crt'},
    "C:\\WINDOWS\\System32\\ole32.dll": {'tree': 'windows-system', 'sha256': '1053ffb858cddbe29eaaa6a5b0836b88c7cd11fbd58605288600e507c06db443', 'route': 'shared-dynamic-crt'},
    "C:\\WINDOWS\\System32\\OLEAUT32.dll": {'tree': 'windows-system', 'sha256': 'e3fcdbbf040fd1e3c3504876cf060ac3908c134ac81b3d0c57f0f735769280ea', 'route': 'shared-dynamic-crt'},
    "C:\\WINDOWS\\SYSTEM32\\PROPSYS.dll": {'tree': 'windows-system', 'sha256': '1d9e7fc09a540c6b23d239f2dceeb0a57a7a1f51e1c90ad28401ecb202f4b39b', 'route': 'shared-dynamic-crt'},
    "C:\\WINDOWS\\System32\\psapi.DLL": {'tree': 'windows-system', 'sha256': '6c8ebe6621224d11ded0c920873d67b5255fd515e8c4ea803cd587c8232bee5c', 'route': 'no-dynamic-crt'},
    "C:\\WINDOWS\\System32\\RPCRT4.dll": {'tree': 'windows-system', 'sha256': 'c060f02c11fb19c9c8a30b5077a87cdb17d4be40f08070a539ec73eb53402775', 'route': 'no-dynamic-crt'},
    "C:\\WINDOWS\\System32\\sechost.dll": {'tree': 'windows-system', 'sha256': 'b4a345ad9af0635f50e27eea8ae0ff37255dca90e6d5991bdbc4806fb02aaa72', 'route': 'no-dynamic-crt'},
    "C:\\WINDOWS\\SYSTEM32\\Secur32.dll": {'tree': 'windows-system', 'sha256': '4050dfd0d4e04e8d013cb16c09d90c2177e2b7e4f102f5931187b2bd0c9d14fc', 'route': 'no-dynamic-crt'},
    "C:\\WINDOWS\\System32\\SHCORE.dll": {'tree': 'windows-system', 'sha256': '60fa3face0cfeccd442ef8c10f0d98f7991998784d21c8f7b77fc1048b222c95', 'route': 'shared-dynamic-crt'},
    "C:\\WINDOWS\\System32\\shell32.DLL": {'tree': 'windows-system', 'sha256': 'c55a5f3b6ef059871fe2a0c8d82f086e0998d1154023e3ecf49698b97f9341f6', 'route': 'shared-dynamic-crt'},
    "C:\\WINDOWS\\System32\\shlwapi.dll": {'tree': 'windows-system', 'sha256': '77b883ae848e1209b17ded14e6558656651f84d47cd656d1d3c118cc5409ed5b', 'route': 'shared-dynamic-crt'},
    "C:\\WINDOWS\\SYSTEM32\\SSPICLI.DLL": {'tree': 'windows-system', 'sha256': '5aa8f7bbcc7a8a422d14612d9ca1f8a50acd6030eb4bff204a205fec76f27a59', 'route': 'no-dynamic-crt'},
    "C:\\WINDOWS\\System32\\ucrtbase.dll": {'tree': 'windows-system', 'sha256': 'dedb7611e1abc1ff3852dcac3d4c93a048d729e25b061973b9969f22698f14ca', 'route': 'console-api-import', 'console_imports': ['api-ms-win-core-console-l1-1-0.dll!WriteConsoleW'], 'name_hits': ['WriteConsole'], 'evidence': 'shared-crt-console-stdio-needs-console-fd'},
    "C:\\WINDOWS\\System32\\USER32.dll": {'tree': 'windows-system', 'sha256': 'f285937030bcb325cad39ee5be4818f6666241229adeadea4ff1ae469dfd7ef3', 'route': 'no-dynamic-crt'},
    "C:\\WINDOWS\\SYSTEM32\\VERSION.dll": {'tree': 'windows-system', 'sha256': 'cea99f212af557a9613150c5509631403ed0f05f5d9a06ac42039bd59b40e39a', 'route': 'shared-dynamic-crt'},
    "C:\\WINDOWS\\System32\\win32u.dll": {'tree': 'windows-system', 'sha256': 'd46a695db805e808efa63d1095ce3e1b6be9c0155dad405d444530efc1ed0362', 'route': 'no-dynamic-crt'},
    "C:\\WINDOWS\\SYSTEM32\\windows.storage.dll": {'tree': 'windows-system', 'sha256': 'a0d41fcfd66f4fbba8dbb84776c7d344f66969ce8b6edac19b3ac1dd737a628a', 'route': 'shared-dynamic-crt'},
    "C:\\WINDOWS\\System32\\WS2_32.dll": {'tree': 'windows-system', 'sha256': 'b123b00c46c415d7baeaada58c29c3e6920895db836ee4c0cfee49d738af60ad', 'route': 'shared-dynamic-crt'},
}


def test_saved_native_loaded_image_dispositions():
    """Saved-input cell over the ACTUAL serving interpreter's recorded loaded
    set (A2 Leg 2); skips unless the exact retained record is selected."""
    from windows_launch_graph_fixture import verify_loaded_image_dispositions
    saved = os.environ.get('NEXUS_GRAPH_DISPOSITION_RECORD')
    if not saved:
        pytest.skip('exact saved loaded-set record not selected')
    root = Path(saved)
    source = json.loads((root / 'source-manifest.json').read_text(encoding='utf-8-sig'))
    assert source['commit'] == os.environ['NEXUS_GRAPH_DISPOSITION_COMMIT']
    assert source['tree_hash'] == os.environ['NEXUS_GRAPH_DISPOSITION_TREE']
    result = verify_loaded_image_dispositions(root, PINNED_LOADED_IMAGE_DISPOSITIONS)
    assert result['label'] == 'source-overlay'
    assert result['identity']['pid'] == int(os.environ.get('NEXUS_GRAPH_DISPOSITION_PID', '27300'))
    assert result['images'] == 74
    assert result['counts'] == {'console-api-import': 10, 'console-api-name': 1,
                                'no-dynamic-crt': 14, 'shared-crt-image': 3,
                                'shared-dynamic-crt': 46}
    console = {row['name']: row for row in result['console_route_images']}
    assert set(console) == {'KERNEL32.DLL', 'KERNELBASE.dll', 'NativeWriters.dll',
                            '_native.pyd', '_pydantic_core.cp313-win_amd64.pyd',
                            '_rust.pyd', '_rust_notify.pyd', 'msvcrt.dll', 'python313.dll',
                            'ucrtbase.dll', 'u02_native_ext.pyd'}
    for name, evidence in (
            ('python313.dll', 'interpreter-console-io-needs-console-handle'),
            ('KERNEL32.DLL', 'os-console-api-provider'),
            ('KERNELBASE.dll', 'os-console-api-provider'),
            ('msvcrt.dll', 'shared-crt-console-stdio-needs-console-fd'),
            ('ucrtbase.dll', 'shared-crt-console-stdio-needs-console-fd'),
            ('NativeWriters.dll', 'static-crt-console-init-behaviourally-proven'),
            ('u02_native_ext.pyd', 'static-crt-console-init-behaviourally-proven'),
            ('_rust.pyd', 'terminal-gated-write-needs-console-handle'),
            ('_pydantic_core.cp313-win_amd64.pyd', 'terminal-gated-write-needs-console-handle'),
            ('_native.pyd', 'terminal-gated-write-needs-console-handle'),
            ('_rust_notify.pyd', 'terminal-gated-write-needs-console-handle')):
        assert console[name]['evidence'] == evidence, name
    # Retained trees are byte-pinned: no drift outside windows-system.
    for row in result['rows']:
        if row['tree'] != 'windows-system':
            assert row['live_matches_record'], row['path']
    print(f'Loaded-image dispositions: {result["images"]} images, '
          f'os-serviced since record: {sorted(result["os_serviced_images"])}')

