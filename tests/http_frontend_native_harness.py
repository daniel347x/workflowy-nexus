"""Disposable installed-app and native handle witnesses for frontend tests."""
from __future__ import annotations

import ctypes
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path


def stamp(overlay, commit, source_time):
    package = Path(overlay) / "workflowy_mcp"
    (package / "_build_identity.py").write_text(
        f"SOURCE_IDENTITY_SCHEMA=1\nSOURCE_COMMIT={commit!r}\n"
        f"SOURCE_COMMIT_TIME={source_time}\nSOURCE_IDENTITY_KIND='git'\n", encoding="utf-8",
    )
    shutil.rmtree(package / "__pycache__", ignore_errors=True)


def make_installation(root, *, nested=False, private_hop_observers=False):
    """One copied app source, with external-service fixture wiring appended."""
    import workflowy_mcp
    root = Path(root)
    venv, overlay, deployment = root / "venv", root / "installed", root / "deployment"
    subprocess.run(
        [sys._base_executable, "-m", "venv", "--without-pip", str(venv)],
        check=True, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, timeout=120,
    )
    shutil.copytree(Path(workflowy_mcp.__file__).parent, overlay / "workflowy_mcp",
                    ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
    distribution = overlay / "workflowy_nexus_mcp_tools-1.0.1.dist-info"
    distribution.mkdir()
    (distribution / "METADATA").write_text(
        "Metadata-Version: 2.1\nName: workflowy-nexus-mcp-tools\nVersion: 1.0.1\n", encoding="utf-8")
    (distribution / "direct_url.json").write_text("{}", encoding="utf-8")
    stamp(overlay, "a" * 40, 10)
    source = overlay / "workflowy_mcp" / "server.py"
    with source.open("a", encoding="utf-8") as stream:
        stream.write(
            "\n# Disposable test installation: replace external service bodies only.\n"
            "import http_frontend_fixture as _frontend_fixture\n"
            f"_frontend_fixture.configure_root({str(root)!r}, nested={nested!r})\n"
        )
    if private_hop_observers:
        # The copied disposable frontend gets the test observer through its
        # actual bootstrap payload. Production source has no injection switch.
        frontend = overlay / "workflowy_mcp" / "daemon_frontend.py"
        text = frontend.read_text(encoding="utf-8")
        seam = "    from . import server as declarations\n"
        assert text.count(seam) == 1
        frontend.write_text(text.replace(
            seam, seam + "    import http_frontend_fixture as _private_fixture\n"
            f"    _private_fixture.install_private_observers({str(root)!r}, payload)\n",
        ), encoding="utf-8")
    libraries = list(dict.fromkeys(
        path for path in sys.path if path and "site-packages" in path.lower() and Path(path).is_dir()
    ))
    contents = [str(overlay), str(Path(__file__).resolve().parent), *libraries]
    # Execute the dependency environment's own .pth files, including pywin32's
    # DLL binding, without modifying any installed deployment or its selection.
    contents.extend(f"import site; site.addsitedir({path!r})" for path in libraries
                    if Path(path).name.lower() == "site-packages")
    (venv / "Lib" / "site-packages" / "fixture.pth").write_text("\n".join(contents) + "\n", encoding="utf-8")
    interpreter = venv / "Scripts" / "python.exe"
    deployment.mkdir()
    (deployment / "selected.json").write_text(json.dumps({
        "schema_version": 1, "commit": "a" * 40, "environment_path": str(venv),
        "interpreter": str(interpreter), "python_runtime_path": str(Path(sys._base_executable).parent),
        "shim_executable": str(interpreter), "python_version": sys.version,
    }), encoding="utf-8")
    return interpreter, overlay, deployment


def observe_process(pid, log_path):
    from workflowy_mcp.daemon_launch import _WindowsAPI, LaunchDescriptor, HANDLE, DWORD, BOOL
    kernel = _WindowsAPI()
    function = kernel.dll.OpenProcess
    function.restype, function.argtypes = HANDLE, [DWORD, BOOL, DWORD]
    handle = function(0x00100000 | 0x1000, False, pid)
    if not handle:
        raise kernel._error()
    return LaunchDescriptor(kernel, handle, pid, str(log_path), None)


def system_handles(pids):
    """Read the real kernel handle table without duplicating peer job handles."""
    class Entry(ctypes.Structure):
        _fields_ = [
            ("object", ctypes.c_void_p), ("pid", ctypes.c_size_t), ("handle", ctypes.c_size_t),
            ("access", ctypes.c_uint32), ("creator", ctypes.c_uint16), ("type", ctypes.c_uint16),
            ("attributes", ctypes.c_uint32), ("reserved", ctypes.c_uint32),
        ]
    query = ctypes.WinDLL("ntdll").NtQuerySystemInformation
    query.restype = ctypes.c_int32
    query.argtypes = [ctypes.c_uint32, ctypes.c_void_p, ctypes.c_uint32, ctypes.POINTER(ctypes.c_uint32)]
    size = 1024 * 1024
    while True:
        buffer, needed = ctypes.create_string_buffer(size), ctypes.c_uint32()
        status = query(64, buffer, size, ctypes.byref(needed))
        if status == 0:
            break
        if status & 0xFFFFFFFF != 0xC0000004:
            raise OSError(f"native handle snapshot returned NTSTATUS {status & 0xFFFFFFFF:08x}")
        size = max(size * 2, needed.value + 65536)
    count = ctypes.c_size_t.from_buffer(buffer).value
    offset = ctypes.sizeof(ctypes.c_size_t) * 2
    assert offset + count * ctypes.sizeof(Entry) <= size
    rows = []
    for index in range(count):
        entry = Entry.from_buffer(buffer, offset + index * ctypes.sizeof(Entry))
        if entry.pid in pids:
            rows.append({name: getattr(entry, name) for name in ("object", "pid", "handle", "access", "type", "attributes")})
    return rows


def job_members(owner_pid, job_handle):
    """Query a fixture job through a temporary observer handle, closed before failure."""
    from workflowy_mcp.daemon_launch import _WindowsAPI, HANDLE, DWORD, BOOL
    kernel = _WindowsAPI()
    open_process = kernel.dll.OpenProcess
    open_process.restype, open_process.argtypes = HANDLE, [DWORD, BOOL, DWORD]
    query = kernel.dll.QueryInformationJobObject
    query.restype, query.argtypes = BOOL, [HANDLE, ctypes.c_int, ctypes.c_void_p, DWORD, ctypes.c_void_p]
    process = open_process(0x0040, False, owner_pid)  # PROCESS_DUP_HANDLE.
    if not process:
        raise kernel._error()
    observed = HANDLE()
    try:
        if not kernel.dll.DuplicateHandle(process, job_handle, kernel.dll.GetCurrentProcess(),
                                          ctypes.byref(observed), 0, False, 2):
            raise kernel._error()
        class Members(ctypes.Structure):
            _fields_ = [("assigned", DWORD), ("count", DWORD), ("pids", ctypes.c_size_t * 8)]
        members = Members()
        if not query(observed, 3, ctypes.byref(members), ctypes.sizeof(members), None):
            raise kernel._error()
        assert members.count <= 8
        return list(members.pids[:members.count])
    finally:
        kernel.close(observed.value)
        kernel.close(process)
