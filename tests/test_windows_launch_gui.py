"""Private requested-GUI construction controls and explicit native qualification."""
import json
import os
from pathlib import Path
import shutil
import struct
from uuid import uuid4

import pytest

from windows_launch_gui_fixture import pe_subsystem, verify_gui


@pytest.mark.parametrize('subsystem', [2, 3])
def test_gui_subsystem_reads_the_image_not_its_filename(tmp_path, subsystem):
    data = bytearray(256); data[:2] = b'MZ'
    struct.pack_into('<I', data, 0x3c, 64); data[64:68] = b'PE\0\0'
    struct.pack_into('<H', data, 64 + 24 + 68, subsystem)
    image = tmp_path / 'GUI-named.exe'; image.write_bytes(data)
    assert pe_subsystem(image) == subsystem


def synthetic_gui(root):
    console = {'get_console_process_list_count': 0, 'get_console_process_list_error': 6,
        'fresh_conout_opened': False, 'fresh_conout_error': 6, 'no_console': True}
    placement = {'station': 'nonvisible', 'desktop': 'owned', 'console_oracles': console}
    def save(name, row):
        (root / (name + '.json')).write_text(json.dumps(row))
    children, replies, windows = [], [], []
    for pid, label in ((20, 'goto'), (21, 'reuse')):
        identity = {'pid': pid, 'creation_filetime': pid * 100, 'executable': 'private.exe',
            'station': 'nonvisible', 'desktop': 'owned', 'uoi_flags': 0}
        args = ['-g', 'target.md:7'] if label == 'goto' else ['-r', 'target.md']
        children.append({'label': label, 'actual_handle': pid, 'exit_code': 0, 'identity': identity})
        replies.append({'structured_content': {'expected_args': args, 'subsystem': 2, 'executable': 'private.exe',
            'placement': placement, 'file_graph': {'channels': {'stdout': {'file_id_hex': 'daemon'}}}, 'guard': {'file_id_hex': 'guard'}}})
        save('gui-' + label, {**console, 'identity': identity, 'args': args, 'window': pid, 'window_owner': pid,
            'window_visible': False, 'requested_gui': True, 'handles': [{'file_id': None, 'file_type': 2}]})
        windows.append({'pid': pid, 'hwnd': pid, 'visible': False})
    save('gui-outcome', {'daemon_pid': 10, 'daemon_actual_handle': 42, 'daemon_exit': 0,
        'children': children, 'replies': replies})
    save('gui-windows-sample', {'windows': windows})
    save('result', {'targets': [{'pid': 10, 'actual_handle_observation': True, 'exit_code': 0, 'post_exit_file_released': True}]})
    save('target-10.ready', {'console_oracles': console})
    save('late-10', {'console_oracles': console, 'entered': True, 'managed_retired': True})
    (root / 'canonical-10.bin').write_bytes(b'U02-EXIT-FIRST-OUT:10\nU02-EXIT-FIRST-ERR:10\nU02-EXIT-LATE:10\nLaunched WindSurf for target\nLaunched WindSurf for target\n')


@pytest.mark.parametrize('fault', [None, 'console', 'fresh-conout', 'inherits-log', 'inherits-guard',
    'wrong-args', 'wrong-subsystem', 'wrong-image', 'visible-station', 'no-window-sample', 'wrong-birth',
    'no-actual-exit', 'lost-tail'])
def test_gui_oracle_rejects_independent_corruptions(tmp_path, fault):
    synthetic_gui(tmp_path)
    if fault is None:
        assert len(verify_gui(tmp_path)['children']) == 2
        return
    name = {'no-window-sample': 'gui-windows-sample', 'wrong-subsystem': 'gui-outcome',
        'no-actual-exit': 'gui-outcome'}.get(fault, 'gui-goto')
    path = tmp_path / (name + '.json'); row = json.loads(path.read_text())
    if fault == 'console': row['get_console_process_list_count'] = 1
    elif fault == 'fresh-conout': row['fresh_conout_opened'] = True
    elif fault == 'inherits-log': row['handles'].append({'file_id': 'daemon', 'file_type': 1})
    elif fault == 'inherits-guard': row['handles'].append({'file_id': 'guard', 'file_type': 1})
    elif fault == 'wrong-args': row['args'] = ['-r', 'other.md']
    elif fault == 'wrong-subsystem': row['replies'][0]['structured_content']['subsystem'] = 3
    elif fault == 'wrong-image': row['identity']['executable'] = 'installed-editor.exe'
    elif fault == 'visible-station': row['identity']['uoi_flags'] = 1
    elif fault == 'no-window-sample': row['windows'] = []
    elif fault == 'wrong-birth': row['identity']['creation_filetime'] += 1
    elif fault == 'no-actual-exit': row['children'][0]['exit_code'] = 1
    elif fault == 'lost-tail':
        raw = tmp_path / 'canonical-10.bin';raw.write_bytes(raw.read_bytes().replace(b'U02-EXIT-LATE:10\n', b''))
    path.write_text(json.dumps(row))
    with pytest.raises(AssertionError):
        verify_gui(tmp_path)


def test_saved_requested_gui_native_evidence():
    """Recheck actual retained execution after an observer-only correction."""
    saved = os.environ.get('NEXUS_GUI_SAVED_RECORD')
    if not saved:
        pytest.skip('explicit saved native GUI evidence not selected')
    root = Path(saved)
    manifest = json.loads((root / 'source-manifest.json').read_text())
    assert manifest['commit'] == '2132adae725b4afb4eb92b76cf1f8ab311129604'
    assert (root / 'exit-code.txt').read_text().strip() == '0'
    result = verify_gui(root)
    (root / 'independent-gui-oracle.json').write_text(json.dumps(result, indent=2))


# @beacon[
#   id=windows-launch-gui@native,
#   role=test_windows_requested_gui_stub: real requested-window exception,
#   slice_labels=nexus-loading-flow,mci-harness,
#   kind=ast,
#   comment=Compiles and executes a private GUI-subsystem stub through the unchanged WindSurf owner for both argument forms; retains actual windows handles file exclusions console failures and natural exits on the non-visible station without running an installed editor.,
# ]
def test_windows_requested_gui_stub():
    from windows_fixture import run_controller, scratch_root, windows_path
    native, source = os.environ.get('NEXUS_RESTART_NATIVE_PYTHON'), os.environ.get('NEXUS_RESTART_SOURCE_ROOT')
    if not (native and source and shutil.which('pwsh.exe')):
        pytest.skip('explicit native Windows dependency/source inputs unavailable')
    scratch = scratch_root('NEXUS_RESTART_TEST_SCRATCH') / ('gui-' + uuid4().hex)
    run_controller(Path(__file__).with_name('windows_launch_exit_contract.ps1'), scratch,
        ['-SourceRoot', source, '-NativePython', native, '-Scratch', windows_path(scratch), '-Mode', 'gui'], budget=300)
    output = ''.join((scratch / name).read_text(encoding='utf-8-sig', errors='replace')
        for name in ('controller.stdout.log', 'controller.stderr.log'))
    assert (scratch / 'exit-code.txt').read_text().strip() == '0', output + str(scratch)
    result = verify_gui(scratch)
    (scratch / 'independent-gui-oracle.json').write_text(json.dumps(result, indent=2))
    print(f'Actual requested GUI evidence: {scratch}')
