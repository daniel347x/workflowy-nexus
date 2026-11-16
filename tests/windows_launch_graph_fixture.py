"""TEST ONLY: unchanged public launch graphs, stopped callers and sensitive plants.

The only pipes in this module are deliberately blocked caller originals or MCP
protocol channels. They never capture daemon output. All processes are owned
under the shared unlimited job and non-visible station; plants are test-only.
"""
from __future__ import annotations

import asyncio
import ctypes
from ctypes import wintypes as w
import hashlib
import json
import os
from pathlib import Path
import re
import sys
import threading
import time

from windows_launch_exit_fixture import await_file, write_json

PROGRESS = b'U02-GRAPH-NATIVE\x00\xff\n'
MANAGED = b'U02-GRAPH-MANAGED\n'
PLANT = b'U02-GRAPH-HEALTHY-FILE\n'
DIAGNOSTICS = {name: ('U02-GRAPH-DIAGNOSTIC-' + name).encode() for name in
    ('root', 'retained', 'last_resort', 'rich', 'warning', 'asyncio', 'thread', 'unraisable', 'policy_keep')}


def private_environment():
    """Retain isolated fixture/OS inputs, never a provider credential in a payload."""
    ordinary = {'SYSTEMROOT', 'WINDIR', 'COMSPEC', 'PATH', 'PATHEXT', 'TEMP', 'TMP',
        'LOCALAPPDATA', 'APPDATA', 'USERPROFILE', 'HOME', 'PROGRAMFILES', 'PROGRAMFILES(X86)',
        'PROGRAMDATA', 'PUBLIC', 'ALLUSERSPROFILE', 'SYSTEMDRIVE', 'PROCESSOR_ARCHITECTURE',
        'NUMBER_OF_PROCESSORS', 'HTTP_PROXY', 'HTTPS_PROXY', 'NO_PROXY', 'PYTHONDONTWRITEBYTECODE'}
    return {key: value for key, value in os.environ.items() if key.upper() in ordinary
        or key.startswith(('WORKFLOWY_', 'NEXUS_FIXTURE_', 'D2_', 'XDG_'))
        or key == 'NEXUS_RESTART_SOURCE_ROOT'}


def api():
    from windows_launch_file_fixture import native_api
    kernel = native_api()
    # This API is exported by KernelBase, not kernel32 on the allowed host.
    kernel.CompareObjectHandles = ctypes.WinDLL('kernelbase', use_last_error=True).CompareObjectHandles
    signatures = {
        'CompareObjectHandles': (w.BOOL, [w.HANDLE, w.HANDLE]),
        'CreateEventW': (w.HANDLE, [ctypes.c_void_p, w.BOOL, w.BOOL, w.LPCWSTR]),
        'CreateMutexW': (w.HANDLE, [ctypes.c_void_p, w.BOOL, w.LPCWSTR]),
        'ResumeThread': (w.DWORD, [w.HANDLE]),
        'WaitForSingleObject': (w.DWORD, [w.HANDLE, w.DWORD]),
        'GetExitCodeProcess': (w.BOOL, [w.HANDLE, ctypes.POINTER(w.DWORD)]),
        'PeekNamedPipe': (w.BOOL, [w.HANDLE, ctypes.c_void_p, w.DWORD, ctypes.c_void_p,
                                   ctypes.POINTER(w.DWORD), ctypes.c_void_p]),
    }
    for name, (result, arguments) in signatures.items():
        getattr(kernel, name).restype = result
        getattr(kernel, name).argtypes = arguments
    return kernel


def identity(handle, pid):
    kernel = api()
    times = [ctypes.c_uint64() for _ in range(4)]
    assert kernel.GetProcessTimes(handle, *(ctypes.byref(item) for item in times))
    image, length = ctypes.create_unicode_buffer(32768), w.DWORD(32768)
    assert kernel.QueryFullProcessImageNameW(handle, 0, image, ctypes.byref(length))
    return {'pid': pid, 'creation_filetime': times[0].value, 'executable': image.value,
            'user_cpu_100ns': times[3].value}


def process_handles(process):
    class Entry(ctypes.Structure):
        _fields_ = [(name, ctypes.c_size_t) for name in ('handle', 'handle_count', 'pointer_count')] + [
            (name, w.ULONG) for name in ('granted_access', 'object_type_index', 'handle_attributes', 'reserved')]
    query = ctypes.WinDLL('ntdll').NtQueryInformationProcess
    query.argtypes = [w.HANDLE, w.ULONG, ctypes.c_void_p, w.ULONG, ctypes.POINTER(w.ULONG)]
    query.restype = w.LONG
    size = 65536
    while True:
        buffer, required = ctypes.create_string_buffer(size), w.ULONG()
        status = query(process, 51, buffer, size, ctypes.byref(required))
        if status >= 0:
            break
        assert status & 0xffffffff in {0xc0000004, 0x80000005}, hex(status & 0xffffffff)
        size = max(size * 2, required.value)
    count = ctypes.c_size_t.from_buffer(buffer).value
    offset = 2 * ctypes.sizeof(ctypes.c_size_t)
    assert offset + count * ctypes.sizeof(Entry) <= size
    return [{name: getattr(item, name) for name, _ in Entry._fields_}
            for item in (Entry.from_buffer_copy(buffer, offset + i * ctypes.sizeof(Entry)) for i in range(count))]


# @beacon[
#   id=windows-launch-graph@object-exclusion,
#   role=compare_objects: exact-owned arbitrary native handle comparison,
#   slice_labels=nexus-loading-flow,mci-harness,
#   kind=ast,
#   comment=Compares duplicated native objects rather than numeric handles or blocking pipe-name queries; validates exact birth/image and records errors separately while distinguishing positive caller inheritance from earliest target exclusion.,
# ]
def compare_objects(record, sentinels):
    kernel = api()
    process = kernel.OpenProcess(0x1440, False, record['pid'])
    assert process, ctypes.get_last_error()
    try:
        actual = identity(process, record['pid'])
        assert actual['creation_filetime'] == record['creation_filetime']
        assert actual['executable'].casefold() == record['executable'].casefold()
        rows = process_handles(process)
        local_types = {row['handle']: row['object_type_index'] for row in process_handles(kernel.GetCurrentProcess())}
        sentinel_types = {name: local_types[handle] for name, handle in sentinels.items()}
        matches = {name: [] for name in sentinels}
        errors = []
        different_types = []
        for row in rows:
            if row['object_type_index'] not in sentinel_types.values():
                different_types.append(row['handle'])
                continue
            duplicate = w.HANDLE()
            if not kernel.DuplicateHandle(process, row['handle'], kernel.GetCurrentProcess(),
                                          ctypes.byref(duplicate), 0, False, 2):
                errors.append({'handle': row['handle'], 'error': ctypes.get_last_error()})
                continue
            try:
                for name, original in sentinels.items():
                    if kernel.CompareObjectHandles(duplicate, original):
                        matches[name].append(row['handle'])
            finally:
                kernel.CloseHandle(duplicate)
        return {'identity': actual, 'handles': rows, 'matches': matches, 'errors': errors,
                'sentinel_types': sentinel_types, 'different_object_types': different_types,
                'object_comparison': 'CompareObjectHandles; no pipe-name query', 'qpc': time.perf_counter()}
    finally:
        kernel.CloseHandle(process)


# @beacon[
#   id=windows-launch-graph@owned-test-create,
#   role=owned_process: suspended fixture caller or sensitivity plant custody,
#   slice_labels=nexus-loading-flow,mci-harness,
#   kind=ast,
#   comment=Creates only test callers viewers and plants suspended in the inherited contained station; retains original thread exact birth/image complete command/environment bytes zero pre-execution CPU and fresh station facts before resume without replacing product Start/shim children.,
# ]
def owned_process(command, *, environment, handles, stdin, stdout, stderr, flags, label, cwd=None):
    import subprocess
    from windows_fixture_runtime import native_console_placement
    from workflowy_mcp.daemon_launch import _WindowsAPI, _StartupInfoEx, _ProcessInformation
    root = Path(os.environ['D2_EXIT_CASE_ROOT'])
    kernel = api()
    inherited = list(dict.fromkeys([stdin, stdout, stderr, *handles]))
    for handle in inherited:
        assert kernel.SetHandleInformation(handle, 1, 1)
    command_line = subprocess.list2cmdline(command)
    write_json(root / (label + '-command.json'), {'argv': command, 'command_line': command_line,
        'cwd': cwd or os.getcwd(), 'environment': environment, 'flags': flags | 4,
        'handles': inherited, 'product_target': False})
    precheck = native_console_placement()
    assert not precheck['uoi_flags'] & 1
    # Explicit desktop belongs only to these fixture callers/plants. Product
    # Start/shim still creates its target without a desktop parameter.
    native = _WindowsAPI()
    size = ctypes.c_size_t()
    native.dll.InitializeProcThreadAttributeList(None, 1, 0, ctypes.byref(size))
    attributes = ctypes.create_string_buffer(size.value)
    assert native.dll.InitializeProcThreadAttributeList(attributes, 1, 0, ctypes.byref(size))
    try:
        values = (w.HANDLE * len(inherited))(*inherited)
        assert native.dll.UpdateProcThreadAttribute(attributes, 0, 0x20002, values, ctypes.sizeof(values), None, None)
        startup = _StartupInfoEx()
        startup.startup.cb = ctypes.sizeof(startup)
        startup.startup.flags = 0x100
        startup.startup.desktop = precheck['station'] + '\\' + precheck['desktop']
        startup.startup.stdin, startup.startup.stdout, startup.startup.stderr = stdin, stdout, stderr
        startup.attributes = ctypes.cast(attributes, ctypes.c_void_p)
        block_text = '\0'.join(f'{key}={value}' for key, value in sorted(environment.items(), key=lambda item: item[0].upper())) + '\0\0'
        block = ctypes.create_unicode_buffer(block_text)
        info = _ProcessInformation()
        assert native.dll.CreateProcessW(command[0], ctypes.create_unicode_buffer(command_line), None, None,
            True, flags | 4 | 0x400 | 0x80000, block, cwd, ctypes.byref(startup), ctypes.byref(info)), ctypes.WinError(ctypes.get_last_error())
        hp, ht, pid, tid = info.process, info.thread, info.pid, info.tid
    finally:
        native.dll.DeleteProcThreadAttributeList(attributes)
    record = {**identity(hp, pid), 'parent_pid': os.getpid(), 'phase': label,
        'job_name': os.environ['NEXUS_FIXTURE_JOB_NAME'], 'source_root': os.environ['NEXUS_RESTART_SOURCE_ROOT'],
        'spawn_kind': 'test-only suspended caller/viewer/plant', 'before_resume': True,
        'primary_thread_id': tid, 'original_primary_thread_handle': ht, 'station_precheck': precheck}
    write_json(root / (label + '-created.json'), record)
    write_json(root / 'process-records' / f"{pid}-{record['creation_filetime']}.json", record)
    assert record['user_cpu_100ns'] == 0
    from windows_launch_file_fixture import snapshot
    observed = snapshot(pid, record['creation_filetime'], record['executable'], root / (label + '-initial.json'))
    assert observed['command'] == command_line and observed['std_slots'] == {'stdin': stdin, 'stdout': stdout, 'stderr': stderr}
    assert observed['environment_sha256'] == hashlib.sha256(block_text.encode('utf-16-le')).hexdigest()
    assert kernel.ResumeThread(ht) != 0xffffffff
    kernel.CloseHandle(ht)
    return hp, record


def wait_exit(handle, budget=120):
    kernel = api()
    assert kernel.WaitForSingleObject(handle, int(budget * 1000)) == 0, 'fixture actual handle has not exited'
    code = w.DWORD()
    assert kernel.GetExitCodeProcess(handle, ctypes.byref(code))
    return code.value


def packaged_caller(command, environment, inherited):
    """Ask the existing packaged controller to create only its test caller."""
    import subprocess
    from windows_launch_file_fixture import snapshot
    root = Path(os.environ['D2_EXIT_CASE_ROOT'])
    owner = target_record(os.getpid())
    block = '\0'.join(f'{key}={value}' for key, value in sorted(environment.items(), key=lambda item: item[0].upper())) + '\0\0'
    line = subprocess.list2cmdline(command)
    write_json(root / 'graph-caller-request.json', {'owner': owner, 'app': command[0], 'command': line,
        'environment': block, 'cwd': os.getcwd(), 'handles': inherited, 'product_target': False})
    await_file(root / 'graph-caller-created.json')
    record = json.loads((root / 'graph-caller-created.json').read_text(encoding='utf-8-sig'))
    observed = snapshot(record['pid'], record['creation_filetime'], record['executable'], root / 'graph-caller-initial.json')
    assert observed['command'] == line and observed['environment_sha256'] == hashlib.sha256(block.encode('utf-16-le')).hexdigest()
    assert observed['std_slots'] == dict(zip(('stdin', 'stdout', 'stderr'), record['inherited_handles'][:3]))
    handle = api().OpenProcess(0x101000, False, record['pid'])
    assert handle and identity(handle, record['pid'])['creation_filetime'] == record['creation_filetime']
    (root / 'graph-caller-resume').write_text('complete initial command/environment/slots readback retained')
    return handle, record


def target_record(pid):
    root = Path(os.environ['D2_EXIT_CASE_ROOT'])
    paths = list((root / 'process-records').glob(f'{pid}-*.json'))
    assert len(paths) == 1, paths
    return json.loads(paths[0].read_text(encoding='utf-8-sig'))


# @beacon[
#   id=windows-launch-graph@second-crt,
#   role=crt_writes: real UCRT and loaded legacy CRT descriptor writes,
#   slice_labels=nexus-loading-flow,ra-logging,mci-harness,
#   kind=ast,
#   comment=Calls each real CRT write on fd 1 and 2 without changing its mode or table; retains exact invalid-byte partial buffers descriptor file identities actual module paths and returned byte counts separately from managed policy attribution and native DLL finalization.,
# ]
NATIVE_WRITERS_CPP = r'''// TEST ONLY: private static-CRT and C++ writers for the A2 output-edge cell.
// Built with the machine's existing MSVC BuildTools using /MT, so the DLL
// carries its own private CRT instance initialized from the inherited OS
// standard handles. It is never a product module.
#include <windows.h>
#include <stdio.h>
#include <io.h>
#include <fcntl.h>
#include <iostream>

extern "C" __declspec(dllexport) int nw_fmode(void) { return _fmode; }
extern "C" __declspec(dllexport) int nw_crt_write(int fd, const void* buf, unsigned len) {
    return _write(fd, buf, len);
}
extern "C" __declspec(dllexport) long long nw_osfhandle(int fd) {
    return (long long)_get_osfhandle(fd);
}
extern "C" __declspec(dllexport) int nw_printf_line(int channel, const char* text) {
    FILE* stream = channel == 2 ? stderr : stdout;
    int written = fprintf(stream, "%s\n", text);
    if (channel != 2) fflush(stream);
    return written;
}
extern "C" __declspec(dllexport) int nw_printf_buffered(const char* text) {
    return fprintf(stdout, "%s", text);  // deliberately unflushed
}
extern "C" __declspec(dllexport) int nw_flush(int channel) {
    return fflush(channel == 2 ? stderr : stdout);
}
extern "C" __declspec(dllexport) int nw_cpp_write(int channel, const char* text) {
    if (channel == 2) { std::cerr << text << std::endl; }
    else { std::cout << text << std::endl; }
    return 0;
}
namespace {
struct DetachWriter {
    ~DetachWriter() {
        fprintf(stdout, "U02-NW-CPP-DETACH-WRITER\n");
        fflush(stdout);
    }
};
DetachWriter g_detach_writer;
}
'''

NATIVE_WRITERS_EXTENSION_C = r'''/* TEST ONLY: private static-CRT Python C extension writer. Built with /MT so
   the extension carries its own CRT copy beside the interpreter's runtime. */
#define PY_SSIZE_T_CLEAN
#include <Python.h>
#include <io.h>
#include <string.h>
#include <stdlib.h>

static char* g_py_atexit_text = NULL;
static char* g_dll_atexit_text = NULL;

static void py_atexit_writer(void) {
    if (g_py_atexit_text) _write(2, g_py_atexit_text, (unsigned)strlen(g_py_atexit_text));
}
static void dll_atexit_writer(void) {
    if (g_dll_atexit_text) _write(2, g_dll_atexit_text, (unsigned)strlen(g_dll_atexit_text));
}

static PyObject* ext_write_stdout(PyObject* self, PyObject* args) {
    const char* text;
    if (!PyArg_ParseTuple(args, "s", &text)) return NULL;
    PySys_WriteStdout("U02-NW-EXT-STDOUT:%s\n", text);
    Py_RETURN_NONE;
}
static PyObject* ext_write_stderr(PyObject* self, PyObject* args) {
    const char* text;
    if (!PyArg_ParseTuple(args, "s", &text)) return NULL;
    PySys_WriteStderr("U02-NW-EXT-STDERR:%s\n", text);
    Py_RETURN_NONE;
}
static PyObject* ext_write_crt(PyObject* self, PyObject* args) {
    int channel; const char* text;
    if (!PyArg_ParseTuple(args, "is", &channel, &text)) return NULL;
    return PyLong_FromLong(_write(channel, text, (unsigned)strlen(text)));
}
static PyObject* ext_osfhandle(PyObject* self, PyObject* args) {
    int fd;
    if (!PyArg_ParseTuple(args, "i", &fd)) return NULL;
    return PyLong_FromLongLong((long long)_get_osfhandle(fd));
}
static PyObject* ext_arm_py_atexit(PyObject* self, PyObject* args) {
    const char* text;
    if (!PyArg_ParseTuple(args, "s", &text)) return NULL;
    free(g_py_atexit_text);
    g_py_atexit_text = _strdup(text);
    if (Py_AtExit(py_atexit_writer) != 0) {
        PyErr_SetString(PyExc_RuntimeError, "Py_AtExit registration failed");
        return NULL;
    }
    Py_RETURN_NONE;
}
static PyObject* ext_arm_dll_atexit(PyObject* self, PyObject* args) {
    const char* text;
    if (!PyArg_ParseTuple(args, "s", &text)) return NULL;
    free(g_dll_atexit_text);
    g_dll_atexit_text = _strdup(text);
    atexit(dll_atexit_writer);
    Py_RETURN_NONE;
}

static PyMethodDef u02_methods[] = {
    {"write_stdout", ext_write_stdout, METH_VARARGS, "write through the routed sys.stdout adapter"},
    {"write_stderr", ext_write_stderr, METH_VARARGS, "write through the routed sys.stderr adapter"},
    {"write_crt", ext_write_crt, METH_VARARGS, "private static-CRT _write on an fd"},
    {"osfhandle", ext_osfhandle, METH_VARARGS, "private CRT fd handle"},
    {"arm_py_atexit", ext_arm_py_atexit, METH_VARARGS, "register a Py_AtExit writer"},
    {"arm_dll_atexit", ext_arm_dll_atexit, METH_VARARGS, "register a static-CRT atexit writer"},
    {NULL, NULL, 0, NULL}};

static struct PyModuleDef u02_module = {
    PyModuleDef_HEAD_INIT, "u02_native_ext", "TEST ONLY private static-CRT extension", -1, u02_methods};

PyMODINIT_FUNC PyInit_u02_native_ext(void) { return PyModule_Create(&u02_module); }
'''


def write_native_writer_sources(root=None):
    """Persist the pinned native writer sources for the contained MSVC build."""
    root = Path(root) if root else Path(os.environ['NEXUS_FIXTURE_SCRATCH']) / 'native-writers-src'
    root.mkdir(parents=True, exist_ok=True)
    written = {}
    for name, text in (('NativeWriters.cpp', NATIVE_WRITERS_CPP),
                       ('NativeExtension.c', NATIVE_WRITERS_EXTENSION_C)):
        path = root / name
        path.write_text(text, encoding='utf-8', newline='\n')
        written[name] = hashlib.sha256(path.read_bytes()).hexdigest()
    write_json(root / 'sources-manifest.json', written)
    return written


def _pe_imported_dlls(path):
    """Import-table names only; proves the private/static-CRT premise."""
    import struct
    raw = Path(path).read_bytes()
    pe = struct.unpack_from('<I', raw, 0x3c)[0]
    assert raw[pe:pe + 4] == b'PE\0\0' and struct.unpack_from('<H', raw, pe + 4)[0] == 0x8664
    optional = pe + 24
    assert struct.unpack_from('<H', raw, optional)[0] == 0x20b
    import_rva, import_size = struct.unpack_from('<II', raw, optional + 120)
    if not import_rva:
        return []
    optional_size = struct.unpack_from('<H', raw, pe + 20)[0]
    sections = struct.unpack_from('<H', raw, pe + 6)[0]
    table = []
    for index in range(sections):
        offset = optional + optional_size + index * 40
        # PE section headers are VirtualSize, VirtualAddress, SizeOfRawData,
        # PointerToRawData in that order. Map RVAs through the actual raw file
        # offset, never through SizeOfRawData mistaken for a file pointer.
        virtual_size, virtual, raw_size, raw_pointer = struct.unpack_from('<IIII', raw, offset + 8)
        table.append((virtual, max(virtual_size, raw_size, 1), raw_pointer))
    def to_offset(rva):
        for virtual, size, pointer in table:
            if virtual <= rva < virtual + size:
                return pointer + (rva - virtual)
        raise AssertionError(hex(rva))
    names = []
    directory = to_offset(import_rva)
    while True:
        characteristics, _timestamp, _forwarder, name_rva, _first_thunk = struct.unpack_from('<IIIII', raw, directory)
        if not characteristics and not name_rva:
            break
        start = to_offset(name_rva)
        end = raw.index(b'\0', start)
        names.append(raw[start:end].decode('ascii'))
        directory += 20
    return names


CONSOLE_API_NAMES = (b'AllocConsole', b'AttachConsole', b'WriteConsole', b'CONOUT$',
                     b'_WindowsConsoleIO')
SHARED_CRT_IMAGE_NAMES = ('ucrtbase.dll', 'msvcrt.dll', 'msvcp_win.dll', 'msvcp140.dll',
                          'vcruntime140.dll', 'vcruntime140_1.dll', 'concrt140.dll',
                          'vcomp140.dll')
# Where a shared dynamic CRT image may legitimately live in a recorded loaded
# set. The same basename anywhere else is a second, unproven CRT copy.
SHARED_CRT_TREES = ('windows-system', 'allowed-base')
REACHABILITY_EVIDENCE = {
    'os-console-api-provider':
        'OS provider/exporter of the console APIs (implementation or forwarder), '
        'not itself a call site; both recorded stages prove no console exists.',
    'shared-crt-console-stdio-needs-console-fd':
        'CRT WriteConsole path requires a console fd; the record shows the shared '
        'CRT fd 1/2 bound to the per-PID disk file (U02 Leg 15 proved fd 1/2 exactness).',
    'interpreter-console-io-needs-console-handle':
        'CPython _WindowsConsoleIO/CONOUT$/WriteConsole are constructed only for '
        'console std handles; the record shows disk handles, a routed stdout and '
        'no console at any stage.',
    'static-crt-console-init-behaviourally-proven':
        'Static-CRT console-init import; the same record exercised this sha-pinned '
        'image writing fd 1/2 with every byte landing in the per-PID file.',
    'terminal-gated-write-needs-console-handle':
        'Rust-style terminal path gated on an is-terminal handle; the record shows '
        'disk std handles with no console mode and no console at any stage.',
}


def _pe_layout(raw):
    """PE32+ imagebase, data directories and RVA->file-offset map."""
    import struct
    pe = struct.unpack_from('<I', raw, 0x3c)[0]
    assert raw[pe:pe + 4] == b'PE\0\0' and struct.unpack_from('<H', raw, pe + 4)[0] == 0x8664
    optional = pe + 24
    assert struct.unpack_from('<H', raw, optional)[0] == 0x20b
    imagebase = struct.unpack_from('<Q', raw, optional + 24)[0]
    optional_size = struct.unpack_from('<H', raw, pe + 20)[0]
    sections = struct.unpack_from('<H', raw, pe + 6)[0]
    dirs = {}
    for index in range(16):
        rva, size = struct.unpack_from('<II', raw, optional + 112 + index * 8)
        if rva:
            dirs[index] = (rva, size)
    table = []
    for index in range(sections):
        offset = optional + optional_size + index * 40
        virtual_size, virtual, raw_size, raw_pointer = struct.unpack_from('<IIII', raw, offset + 8)
        table.append((virtual, max(virtual_size, raw_size, 1), raw_pointer))

    def to_offset(rva):
        for virtual, size, pointer in table:
            if virtual <= rva < virtual + size:
                if pointer == 0:
                    return None  # uninitialized virtual section, no file bytes
                return pointer + (rva - virtual)
        return None

    return imagebase, dirs, to_offset


def _pe_thunk_names(raw, rva, to_offset):
    """Hint/name-table walk shared by the static and delay-load readers."""
    import struct
    names = []
    thunk = to_offset(rva) if rva else None
    if thunk is None:
        return names
    while thunk + 8 <= len(raw):
        value = struct.unpack_from('<Q', raw, thunk)[0]
        if not value:
            break
        if value & (1 << 63):
            names.append('#%d' % (value & 0xffff))
        else:
            hint_off = to_offset(value & 0x7fffffff)
            if hint_off is not None:
                end = raw.index(b'\0', hint_off + 2)
                names.append(raw[hint_off + 2:end].decode('ascii', 'replace'))
        thunk += 8
    return names


def _pe_import_entries(raw, rva, to_offset):
    """Static import directory: [(dll name, [imported function names])]."""
    import struct
    entries = []
    directory = to_offset(rva) if rva else None
    if directory is None:
        return entries
    while directory + 20 <= len(raw):
        chars, _ts, _fwd, name_rva, first_thunk = struct.unpack_from('<IIIII', raw, directory)
        if not chars and not name_rva:
            break
        name_off = to_offset(name_rva)
        dll = raw[name_off:raw.index(b'\0', name_off)].decode('ascii', 'replace') if name_off else '?'
        entries.append((dll, _pe_thunk_names(raw, chars or first_thunk, to_offset)))
        directory += 20
    return entries


def _pe_delay_entries(raw, rva, size, to_offset, imagebase):
    """Delay-load import directory: ImgDelayDescr, one form per directory.

    Modern MS binaries emit the compact 32-byte RVA form (grAttrs dlattrRva:
    DWORD fields szName/phmod/pIAT/pINT/pBoundIAT/pUnloadIAT/dwTimeStamp).
    Without dlattrRva the descriptor uses 8-byte VA fields (64-byte stride)
    rebased by imagebase. The directory size, when nonzero, must divide by
    the chosen stride, which would otherwise misread every later entry.
    """
    import struct
    entries = []
    offset = to_offset(rva) if rva else None
    if offset is None:
        return entries
    rva_form = struct.unpack_from('<I', raw, offset)[0] & 1
    stride = 32 if rva_form else 64
    while offset + stride <= len(raw):
        attrs = struct.unpack_from('<I', raw, offset)[0]
        if rva_form:
            name_rva = struct.unpack_from('<I', raw, offset + 4)[0]
            int_rva = struct.unpack_from('<I', raw, offset + 16)[0]
            stamp = struct.unpack_from('<I', raw, offset + 28)[0]
        else:
            name_field, _phmod, int_field = struct.unpack_from('<QQQ', raw, offset + 8)
            name_rva, int_rva = name_field - imagebase, int_field - imagebase
            stamp = struct.unpack_from('<I', raw, offset + 56)[0]
        if not (attrs or name_rva or int_rva or stamp):
            break
        name_off = to_offset(name_rva) if 0 < name_rva < len(raw) else None
        dll = raw[name_off:raw.index(b'\0', name_off)].decode('ascii', 'replace') if name_off else '?'
        entries.append((dll, _pe_thunk_names(raw, int_rva, to_offset)))
        offset += stride
    if size and size % stride == 0 and size // stride not in {len(entries), len(entries) + 1}:
        raise AssertionError(f'delay-load stride mismatch: size {size}, entries {len(entries)}')
    return entries


def loaded_image_imports(path):
    """One image's console-relevant surface: static imports, delay-load
    imports (function names included, not just DLL names) and console API
    name strings found anywhere in the image bytes."""
    raw = Path(path).read_bytes()
    imagebase, dirs, to_offset = _pe_layout(raw)
    static = _pe_import_entries(raw, dirs.get(1, (0, 0))[0], to_offset)
    delay_rva, delay_size = dirs.get(13, (0, 0))
    delay = _pe_delay_entries(raw, delay_rva, delay_size, to_offset, imagebase)
    hits = sorted({name.decode('ascii') for name in CONSOLE_API_NAMES if name in raw})
    return {'static': static, 'delay': delay, 'name_hits': hits}


def _is_shared_crt_image(name):
    lowered = name.lower()
    return lowered in SHARED_CRT_IMAGE_NAMES or lowered.startswith('api-ms-win-crt')


def _is_dynamic_crt_import(name):
    lowered = name.lower()
    return (('msvcrt' in lowered and 'msvcp' not in lowered) or 'ucrt' in lowered
            or 'vcruntime' in lowered or 'api-ms-win-crt' in lowered
            or lowered in ('msvcp140.dll', 'concrt140.dll', 'vcomp140.dll'))


def _console_api_imports(imports):
    found = []
    for source in ('static', 'delay'):
        for dll, functions in imports[source]:
            for function in functions:
                if function in ('AllocConsole', 'AttachConsole', 'FreeConsole') \
                        or function.startswith('WriteConsole'):
                    found.append(f'{dll}!{function}')
    return sorted(found)


def classify_loaded_image(module_name, imports):
    """One of: console-api-import, console-api-name, shared-dynamic-crt,
    shared-crt-image, no-dynamic-crt. Console evidence outranks the CRT
    classes: an image able to open its own console is dispositioned first."""
    if _console_api_imports(imports):
        return 'console-api-import'
    if any(hit for hit in imports['name_hits']):
        return 'console-api-name'
    if _is_shared_crt_image(module_name):
        return 'shared-crt-image'
    if any(_is_dynamic_crt_import(dll) for dll, _functions in imports['static'] + imports['delay']):
        return 'shared-dynamic-crt'
    return 'no-dynamic-crt'


def _record_local_path(path, windows_root):
    """Resolve a recorded module path to a readable file. Windows drive paths
    map onto the WSL mount; a windows_root override lets portable models use
    the same rules without touching the real system directory."""
    text = str(path)
    if windows_root and text.lower().startswith('c:\\windows'):
        return Path(windows_root) / text[len('c:\\windows'):].lstrip('\\')
    normalized = text.replace('\\', '/')
    if len(normalized) > 2 and normalized[1] == ':':
        return Path('/mnt/' + normalized[0].lower() + normalized[2:])
    return Path(text)


def _record_tree(path, record_root, base_root, site_roots, windows_root):
    """Provenance label derived from the record's own recorded roots: the
    record scratch, the base interpreter tree, the interpreter's site trees
    (its own venv plus every borrowed site the record's .pth adds), or the
    Windows system directory."""
    text = str(path).replace('\\', '/').lower()

    def _prefix(value):
        return str(value).replace('\\', '/').lower().rstrip('/') + '/'

    # The record root may be handed over as a WSL mount path while recorded
    # module paths stay Windows-style; accept either spelling of the root.
    record_prefixes = [_prefix(record_root)]
    mount = re.match(r'^/mnt/([a-z])(/.*)$', str(record_root))
    if mount:
        record_prefixes.append(f'{mount.group(1)}:{mount.group(2)}/'.lower())
    if any(text.startswith(prefix) for prefix in record_prefixes):
        return 'fixture-record'
    if base_root and text.startswith(_prefix(base_root)):
        return 'allowed-base'
    for site_root in site_roots:
        if text.startswith(_prefix(site_root)):
            return 'venv-site-packages'
    if text.startswith('c:/windows/'):
        return 'windows-system'
    if windows_root and text.startswith(_prefix(windows_root)):
        return 'windows-system'
    raise AssertionError(f'unrecognized image tree: {path}')


# @beacon[
#   id=windows-launch-graph@loaded-image-dispositions,
#   role=verify_loaded_image_dispositions: saved-input per-image reachability oracle,
#   slice_labels=nexus-loading-flow,mci-harness,
#   kind=ast,
#   comment=Reads every module of a retained record's loaded-set censuses (none dropped), hash-pins the retained trees, derives each image's route from its own PE bytes (static plus delay-load imports and console-name scan) and requires one pinned disposition per image: shared dynamic CRT, no dynamic CRT, or a console route with record-backed reachability evidence; a second CRT copy outside the recorded provenance fails.,
# ]
def verify_loaded_image_dispositions(record_root, pinned, *, windows_root=None):
    """Independent saved-input oracle over a retained graph record.

    ``pinned`` maps every recorded module path to its pinned row: tree,
    recorded sha256, route, console imports, name hits and reachability
    evidence. Retained trees (fixture record, allowed base, venv site
    packages) are byte-pinned to the recorded SHA-256; Windows-serviced OS
    images pin the recorded hash and the derived route, labelling live byte
    drift instead of hiding it. Every console-route image must carry one of
    REACHABILITY_EVIDENCE and the record facts backing that key.
    """
    root = Path(record_root)
    manifest = json.loads((root / 'source-manifest.json').read_text(encoding='utf-8-sig'))
    stages = {}
    modules = {}
    for census_path in sorted(root.glob('output-census-*.json')):
        census = json.loads(census_path.read_text(encoding='utf-8-sig'))
        stages[census_path.name] = census
        for module in census['modules']:
            modules.setdefault(module['path'], module)
    assert stages and modules, 'no output census records a loaded set'
    progress = max(stages.values(), key=lambda item: len(item['modules']))
    # Recorded paths are Windows strings; parent them by split, not by
    # pathlib, which does not treat backslashes as separators on Linux.
    base_root = progress['base_executable'].replace('/', '\\').rsplit('\\', 1)[0]
    venv_executable = progress['executable'].replace('/', '\\')
    venv_root = venv_executable.rsplit('\\', 1)[0].rsplit('\\', 1)[0]
    site_roots = [venv_root]
    for pth in sorted((root / 'deployments' / 'venv' / 'Lib' / 'site-packages').glob('*.pth')):
        for borrowed in re.findall(r'addsitedir\("([^"]+)"\)',
                                   pth.read_text(encoding='utf-8-sig', errors='replace')):
            # The .pth line is Python source: escaped backslashes collapse.
            site_roots.append(borrowed.replace('\\\\', '\\'))
    overlay = progress['sys_path'][0].replace('\\', '/').lower()
    root_text = str(root).replace('\\', '/').lower().rstrip('/')
    mount = re.match(r'^/mnt/([a-z])(/.*)$', root_text)
    root_win = f'{mount.group(1)}:{mount.group(2)}' if mount else root_text
    assert overlay.startswith(root_win) or overlay.startswith(root_text), overlay
    label = 'source-overlay'
    for census in stages.values():
        no_console_oracle(census)
        for fd in ('stdout', 'stderr'):
            handle = census['std_handles'][fd]
            assert handle['file_type'] == 1 and handle['console_mode'] is None, (fd, handle)
        assert census['pyrepl_console_imported'] is False
        descriptors = {row['fd']: row for row in census['ucrt_descriptors']}
        for fd in (1, 2):
            assert descriptors[fd]['file_type'] == 1 and descriptors[fd]['console_mode'] is None
    assert progress['streams']['stdout']['type'] == 'workflowy_mcp.daemon_output._RoutedText'
    assert set(pinned) == set(modules), (
        sorted(set(pinned) - set(modules)), sorted(set(modules) - set(pinned)))
    rows = []
    counts = {}
    for path, module in modules.items():
        row = pinned[path]
        assert row['sha256'] == module['sha256'], path
        local = _record_local_path(path, windows_root)
        try:
            raw = local.read_bytes()
        except OSError as error:
            raise AssertionError(f'unreadable recorded image {path}: {error!r}') from error
        imports = loaded_image_imports(local)
        # Recorded paths are Windows strings; basename by split, not pathlib.
        module_name = str(path).rsplit('\\', 1)[-1].rsplit('/', 1)[-1]
        route = classify_loaded_image(module_name, imports)
        tree = _record_tree(path, root, base_root, site_roots, windows_root)
        assert tree == row['tree'], (path, tree, row['tree'])
        assert route == row['route'], (path, route, row['route'])
        console_imports = _console_api_imports(imports)
        if route in {'console-api-import', 'console-api-name'}:
            assert console_imports == row.get('console_imports', []), (path, console_imports)
            assert sorted(imports['name_hits']) == row.get('name_hits', []), (path, imports['name_hits'])
            assert row['evidence'] in REACHABILITY_EVIDENCE, (path, row.get('evidence'))
            if row['evidence'] == 'static-crt-console-init-behaviourally-proven':
                evidence = json.loads(next(root.glob('native-writers-*.json'))
                                      .read_text(encoding='utf-8-sig'))
                assert module['sha256'] in evidence['build_manifest'].values(), path
                assert any(item.get('file_id_hex') for item in evidence['rows']), path
        else:
            assert not console_imports and not imports['name_hits'], (path, console_imports, imports['name_hits'])
        if route == 'shared-crt-image':
            assert tree in SHARED_CRT_TREES, f'second dynamic CRT outside recorded provenance: {path}'
        live = hashlib.sha256(raw).hexdigest()
        drift = None
        if tree == 'windows-system':
            if live != module['sha256']:
                drift = 'os-serviced-since-record'
        else:
            assert live == module['sha256'], (path, live, module['sha256'])
        counts[route] = counts.get(route, 0) + 1
        rows.append({'path': path, 'name': module_name, 'tree': tree, 'route': route,
                     'recorded_sha256': module['sha256'], 'live_sha256': live,
                     'live_matches_record': live == module['sha256'],
                     'os_serviced_since_record': drift,
                     'console_imports': console_imports,
                     'name_hits': sorted(imports['name_hits']),
                     'evidence': row.get('evidence'),
                     'in_earliest_census': None})
    for name, census in stages.items():
        if name.endswith('000-earliest-file-graph.json'):
            seen = {item['path'] for item in census['modules']}
            for row in rows:
                row['in_earliest_census'] = row['path'] in seen
    return {'record_root': str(root), 'label': label,
            'identity': {'commit': manifest['commit'], 'tree_hash': manifest['tree_hash'],
                         'source_root': manifest['source_root'], 'pid': progress['pid']},
            'stages': sorted(stages), 'images': len(rows), 'counts': counts,
            'console_route_images': [row for row in rows
                                     if row['route'] in {'console-api-import', 'console-api-name'}],
            'os_serviced_images': [row['name'] for row in rows if row['os_serviced_since_record']],
            'rows': rows}


def _nw_expected(submitted, text_mode):
    """Derive expected file bytes; the CRT translates LF in text mode."""
    return submitted.replace(b'\n', b'\r\n') if text_mode else submitted


# @beacon[
#   id=windows-launch-graph@native-writers,
#   role=exercise_native_writers: actual private static-CRT C++ and extension writers,
#   slice_labels=nexus-loading-flow,ra-logging,mci-harness,
#   kind=ast,
#   comment=Loads the contained MSVC-built static-CRT DLL and private static-CRT extension inside the real daemon; drives private CRT fd and buffered stdio writes C++ streams and Python C-API routes with exact bytes and file identity while arming Py_AtExit and CRT-atexit finalizer writers for the post-exit oracle.,
# ]
async def exercise_native_writers(lane):
    import asyncio
    from windows_launch_file_fixture import file_identity
    from workflowy_mcp.daemon_output import current_output_owner
    owner = current_output_owner()
    scratch = Path(os.environ['NEXUS_FIXTURE_SCRATCH'])
    kernel = api()
    build = json.loads((scratch / 'native-writers-build.json').read_text(encoding='utf-8-sig'))
    modules = {'dll': {'path': str(scratch / 'NativeWriters.dll')},
               'extension': {'path': str(scratch / 'u02_native_ext.pyd')}}
    for key, item in modules.items():
        item['sha256'] = hashlib.sha256(Path(item['path']).read_bytes()).hexdigest()
        item['imported_dlls'] = _pe_imported_dlls(item['path'])
    rows = []
    try:
        dll = ctypes.CDLL(modules['dll']['path'])
        dll.nw_crt_write.argtypes = [ctypes.c_int, ctypes.c_void_p, ctypes.c_uint]
        dll.nw_crt_write.restype = ctypes.c_int
        dll.nw_osfhandle.argtypes = [ctypes.c_int]
        dll.nw_osfhandle.restype = ctypes.c_longlong
        dll.nw_printf_line.argtypes = [ctypes.c_int, ctypes.c_char_p]
        dll.nw_printf_buffered.argtypes = [ctypes.c_char_p]
        dll.nw_cpp_write.argtypes = [ctypes.c_int, ctypes.c_char_p]
        modules['dll']['fmode'] = dll.nw_fmode()
        text_mode = modules['dll']['fmode'] == 0x4000

        async def span(name, call, *, submitted, channel=None, note=None, through_crt=False, **extra):
            await asyncio.to_thread(owner.drain)
            start = os.path.getsize(owner.path)
            result = call()
            await asyncio.to_thread(owner.drain)
            end = os.path.getsize(owner.path)
            # Text-mode LF translation belongs to the DLL's private CRT layers;
            # routed-adapter and raw lowio payloads stay byte-exact.
            expected = _nw_expected(submitted, text_mode and through_crt)
            row = {'name': name, 'channel': channel, 'result': result, 'through_crt': through_crt,
                   'submitted_hex': submitted.hex(), 'expected_file_hex': expected.hex(),
                   'text_mode_applied': expected != submitted, 'start': start, 'end': end}
            row.update(extra)
            if note:
                row['note'] = note
            rows.append(row)
            return row

        payload = b'U02-NW-CRT-WRITE-fd1\xfe'
        buffer = ctypes.create_string_buffer(payload)
        row = await span('crt-write-fd1', lambda: dll.nw_crt_write(1, buffer, len(payload)),
            submitted=payload, channel='stdout', through_crt=True,
            file_id_hex=file_identity(kernel, dll.nw_osfhandle(1))['file_id_hex'],
            note='private static-CRT lowio write on fd 1')
        assert row['result'] == len(payload)
        payload = b'U02-NW-CRT-WRITE-fd2\xfe'
        buffer = ctypes.create_string_buffer(payload)
        row = await span('crt-write-fd2', lambda: dll.nw_crt_write(2, buffer, len(payload)),
            submitted=payload, channel='stderr', through_crt=True,
            file_id_hex=file_identity(kernel, dll.nw_osfhandle(2))['file_id_hex'])
        assert row['result'] == len(payload)
        text = b'U02-NW-CRT-PRINTF-LINE'
        row = await span('printf-line-stdout', lambda: dll.nw_printf_line(1, text),
            submitted=text + b'\n', channel='stdout', through_crt=True,
            note='private CRT FILE* printf with explicit flush')
        assert row['result'] == len(text) + 1
        buffered = b'U02-NW-CRT-BUFFERED-PAYLOAD'
        before = os.path.getsize(owner.path)
        returned = dll.nw_printf_buffered(buffered)
        pending = os.path.getsize(owner.path)
        assert pending == before, 'buffered private CRT write appeared before its flush'
        interleave = b'U02-NW-CRT-BUFFERED-INTERLEAVE-fd2\xfe'
        interleave_buffer = ctypes.create_string_buffer(interleave)
        await span('buffered-interleave-fd2', lambda: dll.nw_crt_write(2, interleave_buffer, len(interleave)),
            submitted=interleave, channel='stderr', through_crt=True)
        row = await span('buffered-flush', lambda: dll.nw_flush(1), submitted=buffered, channel='stdout',
            through_crt=True, arrived_only_at_flush=True, size_before_call=before, size_after_call=pending,
            buffered_result=returned)
        for name, text in (('cpp-cout', b'U02-NW-CPP-COUT'), ('cpp-cerr', b'U02-NW-CPP-CERR')):
            await span(name, lambda name=name, text=text: dll.nw_cpp_write(2 if name == 'cpp-cerr' else 1, text),
                submitted=text + b'\n', channel='stderr' if name == 'cpp-cerr' else 'stdout', through_crt=True,
                note='C++ iostream through the private CRT')
        sys.path.insert(0, str(scratch))
        import u02_native_ext
        modules['extension']['loaded'] = u02_native_ext.__file__
        await span('ext-managed-stdout', lambda: u02_native_ext.write_stdout('route'),
            submitted=b'U02-NW-EXT-STDOUT:route\n', channel='stdout',
            note='PySys_WriteStdout through the routed adapter')
        await span('ext-managed-stderr', lambda: u02_native_ext.write_stderr('route'),
            submitted=b'U02-NW-EXT-STDERR:route\n', channel='stderr')
        payload = b'U02-NW-EXT-CRT-fd1::tail'
        row = await span('ext-crt-write-fd1', lambda: u02_native_ext.write_crt(1, payload.decode('ascii')),
            submitted=payload, channel='stdout', through_crt=True,
            file_id_hex=file_identity(kernel, u02_native_ext.osfhandle(1))['file_id_hex'],
            note='extension private static-CRT lowio write')
        assert row['result'] == len(payload)
        payload = b'U02-NW-EXT-CRT-fd2::tail'
        row = await span('ext-crt-write-fd2', lambda: u02_native_ext.write_crt(2, payload.decode('ascii')),
            submitted=payload, channel='stderr', through_crt=True)
        assert row['result'] == len(payload)
        payload = b'U02-NW-EXT-PY-ATEXIT::tail'
        await span('ext-arm-py-atexit', lambda: u02_native_ext.arm_py_atexit(payload.decode('ascii')),
            submitted=b'', after_late_marker=True,
            note='Py_AtExit writer fires after the ordinary fixture late marker during finalization')
        payload = b'U02-NW-EXT-DLL-ATEXIT::tail'
        await span('ext-arm-dll-atexit', lambda: u02_native_ext.arm_dll_atexit(payload.decode('ascii')),
            submitted=b'', after_late_marker=True,
            note='static-CRT atexit fires at the extension DLL detach, process exit')
        rows.append({'name': 'cpp-detach-plan', 'channel': 'stdout', 'submitted_hex': b'U02-NW-CPP-DETACH-WRITER\n'.hex(),
            'expected_file_hex': _nw_expected(b'U02-NW-CPP-DETACH-WRITER\n', text_mode).hex(),
            'text_mode_applied': text_mode, 'through_crt': True, 'after_late_marker': True, 'start': None, 'end': None,
            'note': 'static C++ destructor fires at the native DLL CRT detach, process exit'})
        evidence = {'pid': os.getpid(), 'modules': modules, 'rows': rows,
            'build_manifest': {'NativeWriters.dll': build['artifacts']['NativeWriters.dll']['sha256'],
                               'u02_native_ext.pyd': build['artifacts']['u02_native_ext.pyd']['sha256']},
            'scope': 'Actual private static-CRT C++/extension writers inside the serving daemon; not every native module or real WSL route'}
        write_json(lane / f'native-writers-{os.getpid()}.json', evidence)
        return {'pid': os.getpid(), 'native_writer_rows': len(rows)}
    except BaseException as error:
        import traceback as tb
        write_json(lane / f'native-writers-{os.getpid()}.partial.json', {
            'pid': os.getpid(), 'modules': modules, 'rows': rows,
            'failure': repr(error), 'traceback': tb.format_exc()})
        raise


def _verify_native_writers(root, row, early, data):
    """Independent offline oracle over the saved native-writer evidence."""
    from windows_diagnostic_qualification import byte_facts
    evidence = json.loads((root / f"native-writers-{row['pid']}.json").read_text(encoding='utf-8-sig'))
    build = json.loads((root / 'native-writers-build.json').read_text(encoding='utf-8-sig'))
    assert evidence['pid'] == row['pid']
    assert evidence['build_manifest']['NativeWriters.dll'] == build['artifacts']['NativeWriters.dll']['sha256']
    assert evidence['build_manifest']['u02_native_ext.pyd'] == build['artifacts']['u02_native_ext.pyd']['sha256']
    assert evidence['modules']['dll']['sha256'] == build['artifacts']['NativeWriters.dll']['sha256']
    assert evidence['modules']['extension']['sha256'] == build['artifacts']['u02_native_ext.pyd']['sha256']
    # /MT premise: neither image imports a dynamic CRT; the C++ module imports
    # only the OS kernel surface, the extension adds python313.dll.
    def _dynamic_crt(name):
        lowered = name.lower()
        return ('msvcrt' in lowered or 'ucrt' in lowered or 'vcruntime' in lowered
                or 'api-ms-win-crt' in lowered)
    for name in evidence['modules']['dll']['imported_dlls']:
        assert not _dynamic_crt(name), name
    extension_imports = {name.lower() for name in evidence['modules']['extension']['imported_dlls']}
    assert 'python313.dll' in extension_imports
    assert not any(_dynamic_crt(name) for name in extension_imports)
    late_marker = f"U02-EXIT-LATE:{row['pid']}\n".encode()
    late_index = data.index(late_marker)
    text_mode = evidence['modules']['dll'].get('fmode') == 0x4000
    results = []
    for item in evidence['rows']:
        if item['name'] in {'ext-arm-py-atexit', 'ext-arm-dll-atexit'}:
            continue
        submitted = bytes.fromhex(item['submitted_hex'])
        expected = bytes.fromhex(item['expected_file_hex'])
        assert expected == _nw_expected(submitted, text_mode and item.get('through_crt')), item['name']
        occurrences = data.count(expected)
        assert occurrences == 1, (item['name'], occurrences)
        position = data.index(expected)
        if item.get('after_late_marker'):
            assert position > late_index, item['name']
        if item.get('before_late_marker'):
            assert position < late_index, item['name']
        if item.get('file_id_hex'):
            assert item['file_id_hex'] == early['channels'][item['channel']]['file_id_hex'], item['name']
        if item.get('arrived_only_at_flush'):
            assert item['size_after_call'] == item['size_before_call'], item['name']
        results.append({'name': item['name'], 'expected': byte_facts(expected),
            'occurrences': occurrences, 'position': position, 'late_index': late_index,
            'file_id_verified': bool(item.get('file_id_hex')),
            'text_mode_applied': item.get('text_mode_applied')})
    for name, payload in (('ext-arm-py-atexit', b'U02-NW-EXT-PY-ATEXIT::tail'),
                          ('ext-arm-dll-atexit', b'U02-NW-EXT-DLL-ATEXIT::tail')):
        assert data.count(payload) == 1, name
        position = data.index(payload)
        assert position > late_index, name
        results.append({'name': name, 'expected': {'sha256': hashlib.sha256(payload).hexdigest()},
            'occurrences': 1, 'position': position, 'late_index': late_index})
    return {'pid': row['pid'], 'native_writer_rows': results, 'modules': evidence['modules'],
            'scope': evidence['scope']}


def crt_writes():
    from windows_launch_file_fixture import file_identity
    kernel = api()
    kernel.GetModuleFileNameW.argtypes = [w.HMODULE, w.LPWSTR, w.DWORD]
    kernel.GetModuleFileNameW.restype = w.DWORD
    rows = []
    for library in ('ucrtbase', 'msvcrt'):
        crt = ctypes.CDLL(library, use_errno=True)
        crt._write.argtypes = [ctypes.c_int, ctypes.c_void_p, ctypes.c_uint]
        crt._write.restype = ctypes.c_int
        crt._get_osfhandle.argtypes = [ctypes.c_int]
        crt._get_osfhandle.restype = ctypes.c_ssize_t
        module = ctypes.create_unicode_buffer(32768)
        assert kernel.GetModuleFileNameW(crt._handle, module, len(module))
        for fd in (1, 2):
            # No LF avoids changing or guessing either CRT's initial text mode.
            payload = f'U02-GRAPH-CRT-{library}-{fd}'.encode() + b'\xfe'
            buffer = ctypes.create_string_buffer(payload)
            written = crt._write(fd, buffer, len(payload))
            handle = crt._get_osfhandle(fd)
            row = {'library': library, 'module_path': module.value, 'fd': fd, 'handle': handle,
                'payload_hex': payload.hex(), 'expected_bytes': len(payload), 'actual_bytes': written,
                'physical_lfs': 0, 'file': file_identity(kernel, handle),
                'mode_and_table_unchanged': True, 'attribution': 'native bypass; no authored policy source inferred'}
            rows.append(row)
            assert written == len(payload), row
    root = Path(os.environ['D2_EXIT_CASE_ROOT'])
    write_json(root / f'crt-{os.getpid()}.json', rows)
    return rows


# @beacon[
#   id=windows-launch-graph@diagnostic-routes,
#   role=install: deferred real diagnostic route and policy observations,
#   slice_labels=nexus-loading-flow,ra-logging,mci-harness,
#   kind=ast,
#   comment=Retains a pre-adoption handler and adds fixture tools after normal server import; selected logger/HTTP ASGI/validation session-edge independently-issued-credential default-hook callback/Task emergency CRT static-CRT/C++ extension or DLL witnesses keep exact bodies policy and console facts independent of blocked callers and a stopped viewer.,
# ]
def install():
    """Observe selected real diagnostic routes, never replace a diagnostic hook."""
    if os.environ.get('D2_EXIT_MODE') != 'graph' or getattr(install, '_done', False):
        return
    install._done = True
    if 'http' not in sys.argv:
        return
    if os.environ.get('D2_GRAPH_CASE') == 'dll':
        import atexit
        from windows_native_finalizer import late
        # Registered before the product owner exists: its ordinary managed
        # retirement runs first under atexit's LIFO ordering.
        atexit.register(late)
    from windows_fixture_runtime import native_console_placement, native_output_inventory
    import logging
    retained = logging.StreamHandler(sys.stderr)
    import windows_fixture_hooks
    original = windows_fixture_hooks.configure

    def configure(server, lane):
        original(server, lane)
        if os.environ.get('D2_GRAPH_CASE') in {'diagnostics', 'asgi-errors', 'session-edges', 'credentials'}:
            from windows_diagnostic_qualification import configure as configure_diagnostics
            configure_diagnostics(server, lane)

        @server.mcp.tool(name='d2_graph_progress')
        async def progress() -> dict:
            from workflowy_mcp.daemon_output import current_output_owner
            from workflowy_mcp.diagnostic_policy import record_event, output_snapshot
            import warnings
            from rich.console import Console
            os.write(1, PROGRESS)
            owner = current_output_owner()
            owner.submit(MANAGED, source_id='fixture.graph', template_id='managed')
            messages = {name: value.decode() for name, value in DIAGNOSTICS.items()}
            logging.getLogger().warning(messages['root'])
            retained.handle(logging.LogRecord('fixture.retained', logging.WARNING, __file__, 1, messages['retained'], (), None))
            logging.lastResort.handle(logging.LogRecord('fixture.lastResort', logging.WARNING, __file__, 1, messages['last_resort'], (), None))
            Console(file=sys.stderr, force_terminal=False, color_system=None).print(messages['rich'], markup=False, highlight=False)
            with warnings.catch_warnings():
                warnings.simplefilter('always')
                warnings.warn(messages['warning'], UserWarning)
            asyncio.get_running_loop().call_exception_handler({'message': messages['asyncio'], 'exception': RuntimeError('fixture asyncio detail')})

            def failed_thread():
                raise RuntimeError(messages['thread'])

            thread = threading.Thread(target=failed_thread, name='u02-fixture-exception')
            thread.start()
            await asyncio.to_thread(thread.join)

            class Unraisable:
                def __del__(self):
                    raise RuntimeError(messages['unraisable'])

            unraisable = Unraisable()
            del unraisable
            record_event('U02-GRAPH-CUT', source_id='fixture.graph.policy', template_id='cut', disposition='cut')
            record_event('U02-GRAPH-DEBUG', source_id='fixture.graph.policy', template_id='debug', disposition='debug')
            record_event(messages['policy_keep'], source_id='fixture.graph.policy', template_id='keep', severity='WARNING')
            if os.environ.get('D2_GRAPH_CASE') == 'crt':
                crt_writes()
            if os.environ.get('D2_GRAPH_CASE') == 'dll':
                from windows_native_finalizer import load
                load()
            await asyncio.to_thread(owner.drain)
            sample = output_snapshot()
            write_json(lane / f'diagnostics-{os.getpid()}.json', {'sample': sample,
                'expected_occurrences': {name: 1 for name in DIAGNOSTICS}, 'expected_cut_bytes': 0,
                'expected_debug_bytes': 0, 'retained_handler_before_adoption': True})
            if os.environ.get('D2_GRAPH_CASE') == 'diagnostics':
                from windows_diagnostic_qualification import exercise
                await exercise(server, lane, retained)
            if os.environ.get('D2_GRAPH_CASE') == 'error-hooks':
                from windows_diagnostic_qualification import exercise_error_hooks
                await exercise_error_hooks(lane)
            if os.environ.get('D2_GRAPH_CASE') == 'asgi-errors':
                from windows_diagnostic_qualification import exercise_asgi
                await exercise_asgi(lane)
            if os.environ.get('D2_GRAPH_CASE') == 'session-edges':
                from windows_diagnostic_qualification import exercise_session_edges
                await exercise_session_edges(lane)
            if os.environ.get('D2_GRAPH_CASE') == 'asyncio-errors':
                from windows_diagnostic_qualification import exercise_asyncio
                await exercise_asyncio(lane)
            if os.environ.get('D2_GRAPH_CASE') == 'credentials':
                from windows_diagnostic_qualification import exercise_credentials
                await exercise_credentials(lane)
            if os.environ.get('D2_GRAPH_CASE') == 'native-writers':
                await exercise_native_writers(lane)
            return {'pid': os.getpid(), 'placement': native_console_placement(),
                    'inventory': native_output_inventory('graph-progress'), 'path': owner.path}

    windows_fixture_hooks.configure = configure


def control(method='GET', body=None):
    import urllib.request
    url = f"http://127.0.0.1:{os.environ['WORKFLOWY_MCP_HTTP_PORT']}/mcp/_nexus/drain"
    data = None if body is None else json.dumps(body).encode()
    request = urllib.request.Request(url, data=data, method=method,
        headers={'Authorization': 'Bearer d2-native-fixture-bearer', 'Content-Type': 'application/json'})
    with urllib.request.urlopen(request, timeout=10) as reply:
        return json.load(reply)


def tool_result(value):
    """The pinned FastMCP parsed result is a dataclass, not a Pydantic model."""
    return {'is_error': value.is_error, 'structured_content': value.structured_content,
            'meta': value.meta, 'content': [block.model_dump(mode='json') for block in value.content]}


async def calls():
    from fastmcp import Client
    from fastmcp.client.transports import StreamableHttpTransport
    url = f"http://127.0.0.1:{os.environ['WORKFLOWY_MCP_HTTP_PORT']}/mcp"
    async with Client(StreamableHttpTransport(url, headers={'Authorization': 'Bearer d2-native-fixture-bearer'})) as client:
        ping = await client.call_tool('system', {'verb': 'ping', 'params': {}})
        progress = await client.call_tool('d2_graph_progress', {})
        job = await client.call_tool('d2_native_job', {})
        assert not any(item.is_error for item in (ping, progress, job))
        return {'ping': tool_result(ping), 'progress': tool_result(progress), 'job': tool_result(job)}


def wait_ready():
    deadline = time.monotonic() + 120
    while True:
        try:
            snapshot = control()
            if snapshot['phase'] == 'running':
                return snapshot
        except (OSError, ValueError):
            pass
        assert time.monotonic() < deadline, 'fixture target did not become ready'
        time.sleep(.05)


def drain(handle, snapshot):
    root = Path(os.environ['D2_EXIT_CASE_ROOT'])
    reply = control('POST', {'protocol': 1, 'expected_instance_id': snapshot['instance_id']})
    await_file(root / 'drain-observed')
    write_json(root / 'graph-drain-start.json', {'reply': reply, 'old': snapshot, 'qpc': time.perf_counter()})
    (root / 'release-job').write_text('drain began; accepted fixture child may complete')
    code = wait_exit(handle)
    assert code == 0 and (root / 'job-completed').exists()
    return {'actual_handle_exit': code, 'qpc': time.perf_counter(), 'accepted_fixture_child_completed': True}


def viewer():
    root = Path(os.environ['D2_EXIT_CASE_ROOT'])
    path = Path(os.environ['D2_GRAPH_VIEW_FILE'])
    with path.open('rb') as source:
        prefix = source.read()
        write_json(root / 'viewer-paused.json', {'pid': os.getpid(), 'path': str(path),
            'bytes_read': len(prefix), 'sha256': hashlib.sha256(prefix).hexdigest(),
            'qpc': time.perf_counter(), 'file_open_while_paused': True})
        await_file(root / 'release-viewer')


# @beacon[
#   id=windows-launch-graph@caller-holds,
#   role=hold_case: both caller originals stopped after real daemon creation,
#   slice_labels=nexus-loading-flow,mci-harness,
#   kind=ast,
#   comment=Runs unchanged public Start or native shim with actual inherited event mutex guard and pipe sentinels; fills both original pipes only after target creation then witnesses independent HTTP/file/accepted-child drain and actual target exit while an independent file viewer is paused before releasing caller pipes.,
# ]
def hold_case(kind):
    import msvcrt
    import subprocess
    root = Path(os.environ['D2_EXIT_CASE_ROOT'])
    kernel = api()
    pipes = [os.pipe(), os.pipe(), os.pipe()]
    null = os.open(os.devnull, os.O_RDWR)
    guard = os.open(root / 'inherited-guard.lock', os.O_CREAT | os.O_RDWR)
    os.write(guard, b'guard')
    os.lseek(guard, 0, os.SEEK_SET)
    msvcrt.locking(guard, msvcrt.LK_NBLCK, 1)
    event = kernel.CreateEventW(None, True, False, None)
    mutex = kernel.CreateMutexW(None, False, None)
    assert event and mutex
    sentinels = {'event': event, 'mutex': mutex, 'guard': msvcrt.get_osfhandle(guard),
        'extra_pipe': msvcrt.get_osfhandle(pipes[2][1]),
        'caller_stdout': msvcrt.get_osfhandle(pipes[0][1]), 'caller_stderr': msvcrt.get_osfhandle(pipes[1][1])}
    environment = private_environment()
    if kind == 'hold-start':
        wrapper = root / 'graph-public-start.ps1'
        assert wrapper.exists()
        command = [str(Path(os.environ['D2_GRAPH_PWSH'])), '-NoProfile', '-NonInteractive', '-File', str(wrapper)]
    else:
        command = [sys.executable, '-B', '-m', 'workflowy_mcp']
    threads, readers, caller_handle, viewer_handle, target_handle = [], [], None, None, None
    fill_results = [{}, {}]
    try:
        if kind == 'hold-start':
            caller_handle, caller_record = packaged_caller(command, environment,
                [msvcrt.get_osfhandle(null), sentinels['caller_stdout'], sentinels['caller_stderr'], *sentinels.values()])
        else:
            caller_handle, caller_record = owned_process(command, environment=environment, handles=list(sentinels.values()),
                stdin=msvcrt.get_osfhandle(null), stdout=sentinels['caller_stdout'], stderr=sentinels['caller_stderr'],
                flags=subprocess.CREATE_NO_WINDOW | subprocess.CREATE_NEW_PROCESS_GROUP, label='graph-caller')
        deadline = time.monotonic() + 120
        while not list(root.glob('target-*.ready.json')):
            assert time.monotonic() < deadline
            time.sleep(.01)
        ready_path = next(root.glob('target-*.ready.json'))
        early = json.loads(ready_path.read_text())
        target = target_record(early['pid'])
        creator = target_record(target['parent_pid'])
        inherited = compare_objects(creator, sentinels)
        write_json(root / 'caller-inherited-objects.json', inherited)
        assert all(inherited['matches'].values()), inherited
        exclusion = compare_objects(target, sentinels)
        write_json(root / 'target-excluded-objects.json', exclusion)
        assert not exclusion['errors'] and not any(exclusion['matches'].values()), exclusion
        (root / f"target-{target['pid']}.inspected").write_text('earliest object inspection completed')
        target_handle = kernel.OpenProcess(0x101000, False, target['pid'])
        assert target_handle and identity(target_handle, target['pid'])['creation_filetime'] == target['creation_filetime']

        def fill(index):
            fill_results[index]['entered_qpc'] = time.perf_counter()
            try:
                fill_results[index]['written'] = os.write(pipes[index][1], b'F' * (2 * 1024 * 1024))
            except OSError as error:
                fill_results[index]['error'] = repr(error)
            finally:
                fill_results[index]['returned_qpc'] = time.perf_counter()

        for index in (0, 1):
            thread = threading.Thread(target=fill, args=(index,), daemon=True)
            thread.start(); threads.append(thread)
        deadline = time.monotonic() + 10
        while True:
            buffered = []
            for read, _ in pipes[:2]:
                count = w.DWORD()
                assert kernel.PeekNamedPipe(msvcrt.get_osfhandle(read), None, 0, None, ctypes.byref(count), None)
                buffered.append(count.value)
            if all(buffered) and all(thread.is_alive() for thread in threads):
                break
            assert time.monotonic() < deadline
            time.sleep(.01)
        held = {'trigger': str(ready_path), 'after_target_creation': True, 'target': target,
                'buffered': buffered, 'fill_entered': [dict(row) for row in fill_results], 'qpc': time.perf_counter()}
        write_json(root / 'caller-holds-started.json', held)
        snapshot = wait_ready()
        assert snapshot['pid'] == target['pid']
        log = root / 'logs' / f"workflowy-mcp-server-{target['pid']}.log"
        viewer_environment = {**environment, 'D2_GRAPH_VIEW_FILE': str(log), '__PYVENV_LAUNCHER__': sys.executable}
        viewer_handle, viewer_record = owned_process([sys._base_executable, '-B', '-I', '-c',
            'from windows_launch_graph_fixture import viewer; viewer()'], environment=viewer_environment,
            handles=[], stdin=msvcrt.get_osfhandle(null), stdout=msvcrt.get_osfhandle(null), stderr=msvcrt.get_osfhandle(null),
            flags=subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP, label='graph-viewer')
        await_file(root / 'viewer-paused.json')
        initial_bytes = log.stat().st_size
        responses = asyncio.run(calls())
        progress_bytes = log.stat().st_size
        assert progress_bytes > initial_bytes
        outcome = drain(target_handle, snapshot)
        assert all(thread.is_alive() for thread in threads)
        assert all('returned_qpc' not in row for row in fill_results)
        assert kernel.WaitForSingleObject(viewer_handle, 0) == 258
        write_json(root / 'graph-outcome.json', {'case': kind, 'target': target, 'caller': caller_record, 'actual_creator': creator,
            'snapshot': snapshot, 'responses': responses, 'outcome': outcome,
            'initial_bytes': initial_bytes, 'progress_bytes': progress_bytes,
            'both_original_writes_still_pending_at_actual_target_exit': True,
            'viewer_still_paused_at_actual_target_exit': True, 'viewer': viewer_record,
            'evidence_scope': 'native Windows loopback; accepted fixture child; not real WSL workload'})
        kernel.CloseHandle(target_handle)
        target_handle = None
    finally:
        (root / 'release-viewer').write_text('ordinary viewer release')
        (root / 'release-job').write_text('ordinary fixture child release')
        if target_handle and not (root / 'graph-outcome.json').exists():
            # A failed fixture earns no exit credit. Still give its exact owned
            # target the ordinary drain opportunity before shared cleanup.
            cleanup = {'failed_fixture_only': True}
            try:
                current = control()
                assert current['pid'] == target['pid']
                cleanup['reply'] = control('POST', {'protocol': 1, 'expected_instance_id': current['instance_id']})
                cleanup['exit_code'] = wait_exit(target_handle, 30)
            except Exception as error:
                cleanup['unqualified_cleanup_error'] = repr(error)
            write_json(root / 'graph-failed-cleanup.json', cleanup)
        if target_handle:
            kernel.CloseHandle(target_handle)
        # Only now read the original channels. This cleanup is independent of
        # daemon output; it cannot turn an earlier blocked target into success.
        def read_original(index):
            data = bytearray()
            while True:
                block = os.read(pipes[index][0], 65536)
                if not block:
                    break
                data.extend(block)
            (root / f'caller-original-{index}.bin').write_bytes(data)
        for index in (0, 1):
            reader = threading.Thread(target=read_original, args=(index,), daemon=True)
            reader.start(); readers.append(reader)
        for thread in threads:
            thread.join(timeout=10)
        for _, write in pipes[:2]:
            os.close(write)
        if caller_handle:
            caller_exit = wait_exit(caller_handle, 60)
            write_json(root / 'graph-caller-exit.json', {'code': caller_exit, 'actual_handle': True,
                'pipe_fill': fill_results, 'after_target_exit_proof': (root / 'graph-outcome.json').exists()})
            assert caller_exit == 0
            kernel.CloseHandle(caller_handle)
        if viewer_handle:
            assert wait_exit(viewer_handle, 10) == 0
            kernel.CloseHandle(viewer_handle)
        for reader in readers:
            reader.join(timeout=10)
            assert not reader.is_alive()
        for read, _ in pipes[:2]:
            os.close(read)
        for fd in pipes[2]:
            os.close(fd)
        os.close(null); os.close(guard)
        kernel.CloseHandle(event); kernel.CloseHandle(mutex)


def plant():
    from windows_fixture_runtime import install as record_owner, native_console_placement
    record_owner()
    os.write(1, PLANT)
    root = Path(os.environ['D2_EXIT_CASE_ROOT'])
    write_json(root / (os.environ['D2_GRAPH_PLANT'] + '-placement.json'), {
        'pid': os.getpid(), 'qpc': time.perf_counter(), **native_console_placement()})


def plants():
    import msvcrt
    import subprocess
    root = Path(os.environ['D2_EXIT_CASE_ROOT'])
    rows = []
    with open(os.devnull, 'rb') as null:
        for name, flags in [('invisible-console', subprocess.CREATE_NO_WINDOW), ('default-flag-child', 0)]:
            with (root / (name + '.bin')).open('ab', buffering=0) as output:
                environment = {**private_environment(), 'D2_GRAPH_PLANT': name, '__PYVENV_LAUNCHER__': sys.executable}
                handle, record = owned_process([sys._base_executable, '-B', '-I', '-c',
                    'from windows_launch_graph_fixture import plant; plant()'], environment=environment, handles=[],
                    stdin=msvcrt.get_osfhandle(null.fileno()), stdout=msvcrt.get_osfhandle(output.fileno()),
                    stderr=msvcrt.get_osfhandle(output.fileno()), flags=flags, label=name)
                code = wait_exit(handle)
                api().CloseHandle(handle)
                assert code == 0
                rows.append({'name': name, 'record': record, 'exit_code': code, 'normal_creation_flags': flags})
    write_json(root / 'graph-plants.json', rows)


def driver():
    root = Path(os.environ['D2_EXIT_CASE_ROOT'])
    try:
        case = os.environ['D2_GRAPH_CASE']
        if case == 'plants':
            plants()
        else:
            hold_case(case)
    except BaseException:
        import traceback
        (root / 'graph-driver-traceback.txt').write_text(traceback.format_exc())
        raise


def no_console_oracle(placement):
    oracle = placement['console_oracles']
    assert oracle['get_console_process_list_count'] == 0 and oracle['get_console_process_list_error'] == 6
    assert not oracle['fresh_conout_opened'] and oracle['fresh_conout_error'] in {2, 6}
    assert oracle['no_console']


def verify_graph(root):
    """Check saved graph bytes/identity and the selected detailed workload oracle."""
    result = json.loads((root / 'result.json').read_text(encoding='utf-8-sig'))
    case = result['graph_case']
    if case == 'plants':
        rows = json.loads((root / 'graph-plants.json').read_text())
        assert {row['name'] for row in rows} == {'invisible-console', 'default-flag-child'}
        for row in rows:
            assert row['exit_code'] == 0 and row['record']['user_cpu_100ns'] == 0
            assert not row['record']['station_precheck']['uoi_flags'] & 1
            data = (root / (row['name'] + '.bin')).read_bytes()
            assert data == PLANT
            placement = json.loads((root / (row['name'] + '-placement.json')).read_text())
            assert placement['pid'] == row['record']['pid']
            oracle = placement['console_oracles']
            assert oracle['get_console_process_list_count'] > 0 and oracle['fresh_conout_opened']
            try:
                no_console_oracle(placement)
            except AssertionError:
                pass
            else:
                raise AssertionError('native console plant escaped the independent oracle')
        return {'plants': rows, 'healthy_file_bytes': len(PLANT), 'independent_oracle_rejected_both': True}
    assert case in {'hold-start', 'hold-shim', 'crt', 'dll', 'diagnostics', 'error-hooks', 'asgi-errors', 'session-edges', 'asyncio-errors', 'credentials', 'native-writers'}
    outcome = json.loads((root / 'graph-outcome.json').read_text())
    assert outcome['case'] == case
    assert outcome['outcome']['actual_handle_exit'] == 0 and outcome['outcome']['accepted_fixture_child_completed']
    assert outcome['both_original_writes_still_pending_at_actual_target_exit']
    assert outcome['viewer_still_paused_at_actual_target_exit']
    assert outcome['progress_bytes'] > outcome['initial_bytes']
    holds = json.loads((root / 'caller-holds-started.json').read_text())
    assert holds['after_target_creation'] and all(holds['buffered'])
    assert len(holds['fill_entered']) == 2 and all('returned_qpc' not in row for row in holds['fill_entered'])
    assert holds['qpc'] < outcome['outcome']['qpc']
    inherited = json.loads((root / 'caller-inherited-objects.json').read_text())
    excluded = json.loads((root / 'target-excluded-objects.json').read_text())
    expected = {'event', 'mutex', 'guard', 'extra_pipe', 'caller_stdout', 'caller_stderr'}
    assert set(inherited['matches']) == set(excluded['matches']) == expected
    assert set(inherited['sentinel_types']) == set(excluded['sentinel_types']) == expected
    assert inherited['sentinel_types'] == excluded['sentinel_types']
    assert all(inherited['matches'].values()) and not any(excluded['matches'].values()) and not excluded['errors']
    target = outcome['target']
    assert excluded['identity']['creation_filetime'] == target['creation_filetime']
    row = next(row for row in result['targets'] if row['pid'] == target['pid'])
    assert len(result['targets']) == 1 and row['actual_handle_observation'] and row['exit_code'] == 0 and row['post_exit_file_released']
    early = json.loads((root / f"target-{target['pid']}.ready.json").read_text())
    late = json.loads((root / f"late-{target['pid']}.json").read_text())
    no_console_oracle(early); no_console_oracle(late)
    assert late['entered'] and late['managed_retired']
    assert early['channels']['stdout']['file_id_hex'] == early['channels']['stderr']['file_id_hex']
    assert early['read_lifetime_handles'] and early['delete_file_error'] == 32
    data = (root / f"canonical-{target['pid']}.bin").read_bytes()
    dll = None
    if case == 'dll':
        from windows_native_finalizer import verify
        dll = verify(root, row, early, data)
    diagnostic_matrix = None
    if case in {'diagnostics', 'error-hooks', 'asgi-errors', 'session-edges', 'asyncio-errors', 'credentials'}:
        from windows_diagnostic_qualification import verify
        diagnostic_matrix = verify(root, row, data)
    native_writers_result = None
    if case == 'native-writers':
        native_writers_result = _verify_native_writers(root, row, early, data)
    markers = [PROGRESS, MANAGED, f"U02-EXIT-FIRST-OUT:{target['pid']}\n".encode(),
               f"U02-EXIT-FIRST-ERR:{target['pid']}\n".encode(), f"U02-EXIT-LATE:{target['pid']}\n".encode()]
    for marker in markers:
        assert data.count(marker) == 1
    crt_rows = []
    if case == 'crt':
        crt_rows = json.loads((root / f"crt-{target['pid']}.json").read_text())
        assert {(row['library'], row['fd']) for row in crt_rows} == {('ucrtbase', 1), ('ucrtbase', 2), ('msvcrt', 1), ('msvcrt', 2)}
        for row in crt_rows:
            payload = bytes.fromhex(row['payload_hex'])
            assert row['expected_bytes'] == row['actual_bytes'] == len(payload)
            assert row['mode_and_table_unchanged'] and payload.count(b'\n') == row['physical_lfs'] == 0
            assert data.count(payload) == 1
            assert row['file']['file_id_hex'] == early['channels']['stdout']['file_id_hex']
    diagnostics = json.loads((root / f"diagnostics-{target['pid']}.json").read_text())
    assert diagnostics['retained_handler_before_adoption']
    assert set(diagnostics['expected_occurrences']) == set(DIAGNOSTICS)
    diagnostic_rows = []
    for name, marker in DIAGNOSTICS.items():
        assert diagnostics['expected_occurrences'][name] == 1 and data.count(marker) == 1, (name, data.count(marker))
        lines = [line for line in data.splitlines(keepends=True) if marker in line]
        diagnostic_rows.append({'route': name, 'marker_hex': marker.hex(), 'expected': 1, 'actual': data.count(marker),
            'matched_lines_hex': [line.hex() for line in lines], 'matched_line_bytes': sum(map(len, lines)),
            'matched_physical_lfs': sum(line.count(b'\n') for line in lines),
            'matched_lines_sha256': hashlib.sha256(b''.join(lines)).hexdigest()})
    assert data.count(b'U02-GRAPH-CUT') == 0 and data.count(b'U02-GRAPH-DEBUG') == 0
    sample = diagnostics['sample']
    assert not sample['debug_enabled']
    decisions = sample['sources']['fixture.graph.policy']
    for template, decision in [('cut', 'cut'), ('debug', 'debug_muted'), ('keep', 'emitted')]:
        assert decisions[template]['seen'] == 1 and decisions[template][decision] == 1
    return {'case': case, 'pid': target['pid'], 'actual_exit': 0, 'bytes': len(data),
        'lfs': data.count(b'\n'), 'sha256': hashlib.sha256(data).hexdigest(),
        'markers': [{'hex': marker.hex(), 'bytes': len(marker), 'lfs': marker.count(b'\n'),
                     'expected': 1, 'actual': data.count(marker)} for marker in markers],
        'arbitrary_object_exclusion_scope': 'earliest target checkpoint, not suspended pre-resume',
        'diagnostics': diagnostic_rows, 'policy': decisions, 'cached_prefix': sample['file_observation'],
        'crt_rows': crt_rows, 'native_dll': dll, 'diagnostic_matrix': diagnostic_matrix,
        'native_writers': native_writers_result,
        'caller_originals_held_after_creation': True, 'viewer_paused_through_actual_exit': True}
