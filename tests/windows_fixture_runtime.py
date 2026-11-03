"""TEST ONLY: interpreter identity before dependency/server imports.

Imported by the private venv's first .pth line. Each process writes a separate
record atomically; no concurrent append or launcher-parent lifetime is assumed.
"""
from __future__ import annotations

import ctypes
from ctypes import wintypes
import json
import os
from pathlib import Path
import sys


def install():
    try:
        _install()
    except Exception as error:
        # site.addpackage catches Exception and otherwise continues startup.
        # A fixture must not serve unowned if its first ownership write fails.
        raise SystemExit("native fixture ownership/bootstrap failed") from error


def _install():
    scratch = Path(os.environ["NEXUS_FIXTURE_SCRATCH"])
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.GetCurrentProcess.restype = wintypes.HANDLE
    kernel.QueryFullProcessImageNameW.argtypes = [wintypes.HANDLE, wintypes.DWORD, wintypes.LPWSTR, ctypes.POINTER(wintypes.DWORD)]
    kernel.GetProcessTimes.argtypes = [wintypes.HANDLE] + [ctypes.POINTER(ctypes.c_uint64)] * 4
    handle = kernel.GetCurrentProcess()
    kernel.GetConsoleWindow.restype = wintypes.HWND
    console = kernel.GetConsoleWindow()
    user = ctypes.WinDLL("user32", use_last_error=True)
    user.IsWindowVisible.argtypes = [wintypes.HWND]
    user.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
    console_owner = wintypes.DWORD()
    if console:
        user.GetWindowThreadProcessId(console, ctypes.byref(console_owner))
    times = [ctypes.c_uint64() for _ in range(4)]
    if not kernel.GetProcessTimes(handle, *(ctypes.byref(item) for item in times)):
        raise ctypes.WinError(ctypes.get_last_error())
    image, length = ctypes.create_unicode_buffer(32768), wintypes.DWORD(32768)
    if not kernel.QueryFullProcessImageNameW(handle, 0, image, ctypes.byref(length)):
        raise ctypes.WinError(ctypes.get_last_error())
    record = {
        "schema": 1, "lane_id": scratch.name, "phase": os.environ.get("NEXUS_FIXTURE_PHASE", "interpreter"),
        "pid": os.getpid(), "parent_pid": os.getppid(), "creation_filetime": times[0].value,
        "executable": image.value, "python_executable": sys.executable,
        "base_executable": sys._base_executable,
        "source_root": os.environ.get("NEXUS_RESTART_SOURCE_ROOT"),
        "port": int(os.environ.get("WORKFLOWY_MCP_HTTP_PORT", "0")),
        "spawn_kind": "venv-interpreter-before-heavy-imports", "before_server_import": True,
        "job_name": os.environ.get("NEXUS_FIXTURE_JOB_NAME"),
        "console_hwnd": console or 0, "console_owner_pid": console_owner.value,
        "console_visible": bool(console and user.IsWindowVisible(console)),
    }
    records = scratch / "process-records"
    records.mkdir(exist_ok=True)
    target = records / f"{record['pid']}-{record['creation_filetime']}.json"
    temporary = target.with_suffix(".tmp")
    with temporary.open("w", encoding="utf-8") as stream:
        json.dump(record, stream)
        stream.flush()
        os.fsync(stream.fileno())
    temporary.replace(target)
    if os.environ.get("D2_NATIVE_LANE") and "http" in sys.argv:
        # Install AFTER the normal server import finishes, never pre-import it.
        # U02 must see the actual production __main__ startup/capture ordering.
        import importlib.abc
        import importlib.machinery

        class FixtureLoader:
            def __init__(self, wrapped):
                self.wrapped = wrapped

            def create_module(self, spec):
                return self.wrapped.create_module(spec)

            def exec_module(self, module):
                self.wrapped.exec_module(module)
                from windows_fixture_hooks import configure
                configure(module, scratch)

        class FixtureFinder:
            def find_spec(self, fullname, path=None, target=None):
                if fullname != "workflowy_mcp.server":
                    return None
                spec = importlib.machinery.PathFinder.find_spec(fullname, path, target)
                spec.loader = FixtureLoader(spec.loader)
                sys.meta_path.remove(self)
                return spec

        sys.meta_path.insert(0, FixtureFinder())
