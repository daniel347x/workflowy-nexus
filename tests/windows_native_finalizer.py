"""TEST ONLY: build and observe an actual import-free native DLL at OS detach.

GNU's existing ELF compiler/PE linker are sufficient; no Windows SDK, install,
new listening image or product launcher is introduced. The DLL deliberately has
no CRT, and therefore is not private/static-CRT qualification.
"""
from __future__ import annotations

import ctypes
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import struct
import subprocess
import time

MAGIC = b'U02-DLL-RECORD\0\xfe'
PREFIX = b'U02-DLL-PAYLOAD:ph=0:ch=0:\0\xff\n'
PAYLOAD_BYTES = 131072
RECORD = struct.Struct('<16s16I8Q96s8I')
FIELDS = ('version', 'phase', 'reason', 'termination', 'pid', 'console_count', 'console_error',
    'conout_opened', 'conout_error', 'write_ok_mask', 'stdout_written', 'stderr_written',
    'stdout_error', 'stderr_error', 'file_info_ok_mask', 'handle_info_ok_mask',
    'qpc', 'filetime', 'initial_out', 'initial_err', 'current_out', 'current_err', 'retained_out', 'retained_err')
APIS = ('GetStdHandle', 'WriteFile', 'GetConsoleProcessList', 'CreateFileW', 'CloseHandle',
    'SetLastError', 'GetLastError', 'GetCurrentProcessId', 'QueryPerformanceCounter',
    'GetSystemTimeAsFileTime', 'GetFileInformationByHandleEx', 'GetHandleInformation')
_dll = None
_retained = []


def payload(phase, channel):
    data = bytearray((index * 17 + 3) & 255 for index in range(PAYLOAD_BYTES))
    prefix = bytearray(PREFIX)
    prefix[19], prefix[24] = ord('0') + phase, ord('0') + channel
    data[:len(prefix)] = prefix
    data[-len(prefix):] = prefix
    return bytes(data)


# @beacon[
#   id=windows-native-finalizer@build,
#   slice_labels=nexus-loading-flow,mci-harness,
#   kind=ast,
#   comment=Builds a private import-free x64 PE DLL from pinned native C with existing GNU tools and retains every command tool hash object binary and disassembly before any contained Windows execution; this is not a new product launcher or CRT.,
# ]
def build(root):
    root.mkdir(parents=True, exist_ok=False)
    source = Path(__file__).with_suffix('.c')
    copied = root / source.name
    copied.write_bytes(source.read_bytes())
    tools = {name: shutil.which(name) for name in ('gcc', 'ld', 'objdump')}
    assert all(tools.values()), 'existing GNU native-fixture construction tools unavailable'
    commands = [
        [tools['gcc'], '-v', '-c', '-O2', '-ffreestanding', '-fno-builtin', '-fno-stack-protector',
         '-fno-asynchronous-unwind-tables', '-fno-unwind-tables', '-mno-red-zone', '-fno-ident',
         str(copied), '-o', str(root / 'native.elf.o')],
        [tools['ld'], '-mi386pep', '--dll', '--entry=DllMain', '--export-all-symbols',
         '--no-insert-timestamp', '--dynamicbase', '--nxcompat',
         '-o', str(root / 'NativeFinalizer.dll'), str(root / 'native.elf.o')],
        [tools['objdump'], '-x', '-d', str(root / 'NativeFinalizer.dll')],
    ]
    records = []
    for index, command in enumerate(commands):
        result = subprocess.run(command, capture_output=True, timeout=30)
        (root / f'build-{index}.stdout').write_bytes(result.stdout)
        (root / f'build-{index}.stderr').write_bytes(result.stderr)
        records.append({'argv': command, 'exit_code': result.returncode})
        assert result.returncode == 0, result.stderr.decode(errors='replace')
    binary = root / 'NativeFinalizer.dll'
    raw = binary.read_bytes()
    pe = struct.unpack_from('<I', raw, 0x3c)[0]
    assert raw[pe:pe + 4] == b'PE\0\0' and struct.unpack_from('<H', raw, pe + 4)[0] == 0x8664
    assert struct.unpack_from('<H', raw, pe + 24)[0] == 0x20b
    # GNU ld retains an all-zero import-directory terminator even with no
    # imports. Check the actual descriptors, not an invented RVA==0 rule.
    import_rva, import_size = struct.unpack_from('<II', raw, pe + 24 + 120)
    section_count = struct.unpack_from('<H', raw, pe + 6)[0]
    section_table = pe + 24 + struct.unpack_from('<H', raw, pe + 20)[0]
    imports = b''
    for index in range(section_count):
        offset = section_table + 40 * index
        virtual_size, rva, size, file_offset = struct.unpack_from('<IIII', raw, offset + 8)
        if rva <= import_rva < rva + max(size, virtual_size):
            start = file_offset + import_rva - rva
            imports = raw[start:start + import_size]
    assert import_size == 0 or (len(imports) == import_size and not any(imports)), 'DLL imports runtime code'
    listing = (root / 'build-2.stdout').read_text()
    assert all(name in listing for name in ('Configure', 'Execute', 'DllMain'))
    subtools = {}
    for name in ('cc1', 'as'):
        path = subprocess.check_output([tools['gcc'], '-print-prog-name=' + name], text=True, timeout=10).strip()
        subtools[name] = shutil.which(path) if not Path(path).is_absolute() else path
    libraries = set()
    library_records = []
    for path in {*tools.values(), *subtools.values()}:
        probe = subprocess.run(['ldd', path], capture_output=True, text=True, timeout=10)
        assert probe.returncode == 0, probe.stderr
        library_records.append({'path': path, 'output': probe.stdout})
        libraries.update(re.findall(r'(/[\w./+\-]+)', probe.stdout))
    (root / 'tool-libraries.json').write_text(json.dumps(library_records, indent=2))
    (root / 'linker-default-script.txt').write_bytes(subprocess.check_output([tools['ld'], '-mi386pep', '--verbose'], timeout=10))
    record = {'schema': 1, 'commands': records, 'native_kind': 'import-free PE x64, no CRT or Python callback',
        'builder_sha256': hashlib.sha256(Path(__file__).read_bytes()).hexdigest(),
        'tools': {name: {'path': path, 'sha256': hashlib.sha256(Path(path).read_bytes()).hexdigest()}
            for name, path in {**tools, **subtools}.items()},
        'dynamic_libraries': {path: hashlib.sha256(Path(path).read_bytes()).hexdigest() for path in sorted(libraries)},
        'compiler_environment': {name: os.environ.get(name) for name in ('PATH', 'TMPDIR', 'GCC_EXEC_PREFIX',
            'COMPILER_PATH', 'LIBRARY_PATH', 'CPATH', 'C_INCLUDE_PATH', 'SOURCE_DATE_EPOCH', 'LANG', 'LC_ALL')},
        'files': {path.name: {'bytes': path.stat().st_size, 'sha256': hashlib.sha256(path.read_bytes()).hexdigest()}
            for path in root.iterdir() if path.is_file()}}
    (root / 'build.json').write_text(json.dumps(record, indent=2))
    return binary


# @beacon[
#   id=windows-native-finalizer@load,
#   slice_labels=nexus-loading-flow,ra-logging,mci-harness,
#   kind=ast,
#   comment=Loads the pinned private DLL in the contained actual daemon and records the full configuration bytes Win32 addresses owning modules offsets and same-file duplicate handles before configuration; execution and OS process-detach use no Python callback or second destination.,
# ]
def load():
    global _dll
    from ctypes import wintypes as w
    from windows_launch_file_fixture import native_api, file_identity, write_json
    from windows_fixture_runtime import native_console_placement
    from workflowy_mcp.daemon_output import current_output_owner
    root = Path(os.environ['D2_EXIT_CASE_ROOT'])
    path = root / 'NativeFinalizer.dll'
    kernel = native_api()
    functions = APIS
    originals = [kernel.GetStdHandle(number & 0xffffffff) for number in (-11, -12)]
    for handle in originals:
        retained = w.HANDLE()
        assert kernel.DuplicateHandle(kernel.GetCurrentProcess(), handle, kernel.GetCurrentProcess(),
            ctypes.byref(retained), 0, False, 2)
        _retained.append(retained.value)
    config = (ctypes.c_void_p * 16)(*[ctypes.cast(getattr(kernel, name), ctypes.c_void_p).value
        for name in functions], *originals, *_retained)
    _dll = ctypes.WinDLL(str(path))
    _dll.Configure.argtypes, _dll.Configure.restype = [ctypes.c_void_p], None
    _dll.Execute.argtypes, _dll.Execute.restype = [w.DWORD], None
    kernel.GetModuleHandleExW.argtypes = [w.DWORD, ctypes.c_void_p, ctypes.POINTER(w.HMODULE)]
    kernel.GetModuleHandleExW.restype = w.BOOL
    kernel.GetModuleFileNameW.argtypes = [w.HMODULE, w.LPWSTR, w.DWORD]
    kernel.GetModuleFileNameW.restype = w.DWORD
    apis, modules = [], {}
    for name, address in zip(functions, config):
        module = w.HMODULE()
        assert kernel.GetModuleHandleExW(6, address, ctypes.byref(module))
        filename = ctypes.create_unicode_buffer(32768)
        assert kernel.GetModuleFileNameW(module, filename, len(filename))
        if filename.value not in modules:
            module_bytes = Path(filename.value).read_bytes()
            modules[filename.value] = {'bytes': len(module_bytes), 'sha256': hashlib.sha256(module_bytes).hexdigest()}
        apis.append({'name': name, 'address': address, 'module': filename.value,
            'module_base': module.value, 'module_offset': address - module.value})
    ticks, frequency = ctypes.c_uint64(), ctypes.c_uint64()
    assert kernel.QueryPerformanceCounter(ctypes.byref(ticks))
    assert kernel.QueryPerformanceFrequency(ctypes.byref(frequency))
    raw_config = ctypes.string_at(config, ctypes.sizeof(config))
    write_json(root / f'dll-config-{os.getpid()}.json', {'pid': os.getpid(), 'before_configure': True,
        'qpc_ticks': ticks.value, 'qpc_frequency': frequency.value,
        'config_hex': raw_config.hex(), 'config_sha256': hashlib.sha256(raw_config).hexdigest(),
        'apis': apis, 'modules': modules, 'original_handles': originals, 'retained_handles': _retained})
    _dll.Configure(config)
    owner = current_output_owner()
    write_json(root / f'dll-load-{os.getpid()}.json', {'pid': os.getpid(), 'module_handle': _dll._handle,
        'path': str(path), 'sha256': hashlib.sha256(path.read_bytes()).hexdigest(), 'bytes': path.stat().st_size,
        'original_handles': originals, 'retained_handles': _retained,
        'retained_files': [file_identity(kernel, handle) for handle in _retained],
        'managed_retired': owner._finalized, 'qpc': time.perf_counter(), **native_console_placement()})
    _dll.Execute(1)


def late():
    from windows_launch_file_fixture import write_json
    from windows_fixture_runtime import native_console_placement
    from workflowy_mcp.daemon_output import current_output_owner
    root = Path(os.environ['D2_EXIT_CASE_ROOT'])
    owner = current_output_owner()
    write_json(root / f'dll-python-late-{os.getpid()}.json', {'pid': os.getpid(),
        'managed_retired': owner._finalized, 'worker_alive': owner.file_thread.is_alive(),
        'qpc': time.perf_counter(), **native_console_placement()})
    assert _dll is not None and owner._finalized and not owner.file_thread.is_alive()
    _dll.Execute(2)


def records(data):
    result, offset = [], 0
    while (offset := data.find(MAGIC, offset)) >= 0:
        values = RECORD.unpack_from(data, offset)
        row = dict(zip(FIELDS, values[1:25]))
        row['file_ids'] = [values[25][index:index + 24].hex() for index in range(0, 96, 24)]
        row['handle_flags'] = list(values[26:30])
        row.update(offset=offset, hex=data[offset:offset + RECORD.size].hex())
        result.append(row)
        offset += RECORD.size
    return result


# @beacon[
#   id=windows-native-finalizer@verify,
#   slice_labels=nexus-loading-flow,ra-logging,mci-harness,
#   kind=ast,
#   comment=Joins native configuration and API provenance with exact execution retirement and OS-detach bytes their one-producer call order file identities both console primitives and actual interpreter exit; it promises no global native-managed order.,
# ]
def verify(root, target, early, data):
    from windows_launch_graph_fixture import no_console_oracle
    loaded = json.loads((root / f"dll-load-{target['pid']}.json").read_text())
    late_row = json.loads((root / f"dll-python-late-{target['pid']}.json").read_text())
    assert loaded['pid'] == late_row['pid'] == target['pid'] and not loaded['managed_retired']
    assert late_row['managed_retired'] and not late_row['worker_alive']
    no_console_oracle(loaded); no_console_oracle(late_row)
    binary = (root / 'NativeFinalizer.dll').read_bytes()
    assert hashlib.sha256(binary).hexdigest() == loaded['sha256']
    construction = json.loads((root / 'dll-native-construction.json').read_text())
    assert construction['file_sha256'] == loaded['sha256']
    assert all(construction[key] for key in ('module_handle', 'configure', 'execute', 'controller_pid'))
    config = json.loads((root / f"dll-config-{target['pid']}.json").read_text())
    assert config['pid'] == target['pid'] and config['before_configure'] and config['qpc_frequency'] > 0
    addresses = [api['address'] for api in config['apis']]
    assert len(addresses) == 12 and all(addresses)
    assert tuple(api['name'] for api in config['apis']) == APIS
    assert config['original_handles'] == loaded['original_handles'] and config['retained_handles'] == loaded['retained_handles']
    raw_config = struct.pack('<16Q', *addresses, *loaded['original_handles'], *loaded['retained_handles'])
    assert raw_config.hex() == config['config_hex'] and hashlib.sha256(raw_config).hexdigest() == config['config_sha256']
    for api in config['apis']:
        assert api['module_offset'] == api['address'] - api['module_base'] >= 0
        assert config['modules'][api['module']]['sha256'] and config['modules'][api['module']]['bytes'] > 0
    identity = early['channels']['stdout']['file_id_hex']
    assert all(item['file_id_hex'] == identity for item in loaded['retained_files'])
    rows = records(data)
    assert [row['phase'] for row in rows] == [1, 2, 3]
    assert config['qpc_ticks'] < rows[0]['qpc']
    markers, previous_payload_end = [], 0
    for row in rows:
        assert row['version'] == 1 and row['pid'] == target['pid']
        assert row['reason'] == (0 if row['phase'] == 3 else 0xffffffff)
        assert row['termination'] == (1 if row['phase'] == 3 else 0)
        assert row['console_count'] == 0 and row['console_error'] == 6
        assert row['conout_opened'] == 0 and row['conout_error'] in {2, 6}
        assert row['write_ok_mask'] == 3 and row['stdout_written'] == row['stderr_written'] == PAYLOAD_BYTES
        assert row['stdout_error'] == row['stderr_error'] == 0
        assert row['file_info_ok_mask'] == row['handle_info_ok_mask'] == 15
        assert row['file_ids'] == [identity] * 4 and not any(flags & 1 for flags in row['handle_flags'])
        assert [row['initial_out'], row['initial_err']] == loaded['original_handles']
        assert [row['current_out'], row['current_err']] == loaded['original_handles']
        assert [row['retained_out'], row['retained_err']] == loaded['retained_handles']
        assert row['filetime'] < target['exit_filetime'] and row['filetime'] > target['creation_filetime']
        for channel in (1, 2):
            raw = payload(row['phase'], channel)
            assert data.count(raw) == 1
            position = data.index(raw)
            assert previous_payload_end <= position < row['offset']
            previous_payload_end = position + len(raw)
            markers.append({'phase': row['phase'], 'channel': channel, 'bytes': len(raw),
                'physical_lfs': raw.count(b'\n'), 'sha256': hashlib.sha256(raw).hexdigest(),
                'offset': position, 'expected': 1, 'actual': 1})
    assert rows[0]['qpc'] < rows[1]['qpc'] < rows[2]['qpc']
    assert data.index(f"U02-EXIT-LATE:{target['pid']}\n".encode()) < data.index(payload(3, 1))
    return {'records': rows, 'payloads': markers, 'native_dll_finalizer_entered': True,
        'scope': 'private import-free DLL, not private/static CRT or every extension',
        'record_bytes': RECORD.size, 'record_physical_lfs': sum(bytes.fromhex(row['hex']).count(b'\n') for row in rows),
        'native_config': config}
