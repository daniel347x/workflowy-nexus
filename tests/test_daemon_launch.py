"""Contract-v1 ordering/ownership cells; these are not Windows qualification."""
import ctypes
import importlib.util
import json
import os
from pathlib import Path
import shutil
import subprocess
from types import SimpleNamespace

import pytest

from workflowy_mcp import daemon_launch as launch

RENAME_MODULE_PATH = Path(__file__).resolve().parents[1] / 'scripts/WorkflowyNexusDeployment.psm1'


class Kernel:
    def __init__(self, fail=None):
        self.fail = fail
        self.events = []
        self.handles = {}
        self.paths = {}
        self.next = 100
        self.pid, self.process, self.thread = 4321, 9000, 9001
        self.exit = None

    def open_file(self, path, access, share, *, inherit=False, creation=launch.OPEN_EXISTING):
        stage = ("nul" if path == "NUL" else "open" if creation == launch.CREATE_NEW
                 else "rename_handle" if access & launch.DELETE else "lifetime")
        self.events.append((stage, path, access, share, inherit, creation))
        if stage == self.fail:
            raise OSError("fixture " + stage)
        if stage == "open":
            self.paths[path] = object()
        file = "NUL" if path == "NUL" else self.paths[path]
        self.next += 1
        self.handles[self.next] = (file, access, share, inherit, None)
        return self.next

    def duplicate(self, handle, *, target=None, inherit=False):
        stage = "lifetime_duplicate" if target is not None else "duplicate"
        self.events.append((stage, handle, target, inherit))
        if stage == self.fail:
            raise OSError("fixture " + stage)
        self.next += 1
        file, access, share, _, _ = self.handles[handle]
        self.handles[self.next] = (file, access, share, inherit, target)
        return self.next

    def close(self, handle):
        if handle:
            self.events.append(("close", handle))
            self.handles.pop(handle, None)

    def create_process(self, base, argv, cwd, env, handles):
        self.events.append(("create", base, list(argv), cwd, dict(env), handles))
        self.standard = [self.handles[h] for h in handles]
        if self.fail == "create":
            raise OSError("fixture creation failure")
        self.handles[self.process] = self.handles[self.thread] = ("process", 0, 0, False, None)
        return self.pid, self.process, self.thread

    def preserve_collision(self, path, closed):
        self.events.append(("preserve", path, closed))
        if self.fail == "preserve":
            raise OSError("fixture live/collision file")
        if path in self.paths:
            self.paths[closed] = self.paths.pop(path)

    def rename(self, handle, path):
        self.events.append(("rename", handle, path))
        if self.fail == "rename":
            raise OSError("fixture rename failure")
        file = self.handles[handle][0]
        self.paths = {name: value for name, value in self.paths.items() if value is not file}
        self.paths[path] = file

    def resume(self, thread):
        self.events.append(("resume", thread))
        if self.fail == "resume":
            raise OSError("fixture resume failure")

    def poll(self, handle):
        self.events.append(("poll", handle))
        return self.exit

    def terminate_unstarted(self, handle):
        self.events.append(("terminate_unstarted", handle))
        self.handles = {h: row for h, row in self.handles.items() if row[-1] != handle}

    def remove_file(self, path):
        self.events.append(("remove", path))
        self.paths.pop(path, None)


def start(tmp_path, kernel, **kwargs):
    return launch.launch_daemon("allowed-base.exe", "own venv/python.exe",
        ["own venv/python.exe", "-m", "workflowy_mcp", "--transport", "http"],
        cwd=str(tmp_path), env={"KEEP": "λ", "__pyvenv_launcher__": "old"},
        log_directory="relative logs", _kernel=kernel, **kwargs)


def test_binding_before_resume_exact_handles_append_rights_and_process_custody(tmp_path):
    kernel = Kernel()
    canonical = str(tmp_path / "relative logs" / "workflowy-mcp-server-4321.log")
    old_file = kernel.paths[canonical] = object()
    descriptor = start(tmp_path, kernel)
    assert descriptor.pid == 4321 and descriptor.log_path == canonical and descriptor.logging_error is None
    stages = [row[0] for row in kernel.events]
    assert stages.index("create") < stages.index("rename") < stages.index("lifetime_duplicate") < stages.index("resume")
    create = next(row for row in kernel.events if row[0] == "create")
    assert create[1:4] == ("allowed-base.exe", ["own venv/python.exe", "-m", "workflowy_mcp", "--transport", "http"], str(tmp_path))
    assert create[4] == {"KEEP": "λ", "__PYVENV_LAUNCHER__": "own venv/python.exe"}
    assert len(set(create[5])) == 3
    stdin, stdout, stderr = kernel.standard
    assert stdin[0] == "NUL" and stdout[0] is stderr[0]
    assert stdout[1] == stderr[1] == launch.FILE_APPEND_DATA | launch.SYNCHRONIZE | launch.FILE_READ_ATTRIBUTES
    assert not stdout[1] & 2, "FILE_WRITE_DATA would allow position-overwriting native writes"
    assert stdout[2] == stderr[2] == 7 and all(row[3] for row in kernel.standard)
    lifetime = next(row for row in kernel.events if row[0] == "lifetime")
    assert lifetime[2] & launch.FILE_READ_DATA and lifetime[3] == 3 and lifetime[4] is False
    remote = next(row for row in kernel.events if row[0] == "lifetime_duplicate")
    assert remote[2:] == (kernel.process, False)
    assert set(kernel.handles) == {kernel.process, remote[1] + 1}  # process + child's remote lifetime handle
    rename_handle = next(row[1] for row in kernel.events if row[0] == "rename")
    assert kernel.events.index(("close", rename_handle)) < stages.index("lifetime_duplicate")
    closed = next(path for path, value in kernel.paths.items() if value is old_file)
    assert ".closed-" in closed and closed.endswith(".log")
    assert kernel.paths[canonical] is stdout[0]
    assert descriptor.poll() is None
    kernel.exit = 75
    assert descriptor.poll() == 75 and kernel.events[-1] == ("poll", kernel.process)
    descriptor.close()
    assert not any(row[0] == "terminate_unstarted" for row in kernel.events)


@pytest.mark.parametrize("stage", ["open", "rename_handle", "preserve", "rename", "lifetime", "lifetime_duplicate"])
def test_storage_failure_still_resumes_with_existing_file_or_nul(tmp_path, stage):
    kernel = Kernel(stage)
    descriptor = start(tmp_path, kernel)
    assert "log" in descriptor.logging_error and "fixture" in descriptor.logging_error
    assert any(row[0] == "resume" for row in kernel.events)
    assert not any(row[0] in {"terminate_unstarted", "remove"} for row in kernel.events)
    if stage == "open":
        assert descriptor.log_path is None and kernel.standard[1][0] == "NUL"
    else:
        assert descriptor.log_path is not None and kernel.standard[1][0] != "NUL"
        if stage in {"rename_handle", "preserve", "rename"}:
            assert "pending-" in descriptor.log_path
    descriptor.close()


@pytest.mark.parametrize("stage", ["duplicate", "create", "resume"])
def test_creation_failure_releases_own_resources_and_only_unresumed_child(tmp_path, stage):
    kernel = Kernel(stage)
    with pytest.raises(OSError, match="fixture"):
        start(tmp_path, kernel)
    assert not kernel.handles and not kernel.paths
    terminated = [row for row in kernel.events if row[0] == "terminate_unstarted"]
    assert terminated == ([("terminate_unstarted", kernel.process)] if stage == "resume" else [])


def test_path_authority_parent_env_untouched_and_import_is_inert(tmp_path, monkeypatch):
    from workflowy_mcp import broker_protocol
    monkeypatch.setenv("WORKFLOWY_LOG_DIR", "configured relative")
    assert launch.resolve_log_directory(str(tmp_path)) == str(tmp_path / "configured relative")
    env = {"KEEP": "yes"}
    kernel = Kernel()
    child = launch.launch_daemon("base", "venv", ["venv", "-I", "-m", "workflowy_mcp"],
        env=env, cwd=str(tmp_path), _kernel=kernel)
    assert env == {"KEEP": "yes"} and child.log_path.startswith(str(tmp_path / "configured relative"))
    child.close()
    source = Path(launch.__file__).read_text(encoding="utf-8")
    def forbidden(*args, **kwargs):
        raise AssertionError("import performed output/launch/config I/O")
    with monkeypatch.context() as patch:
        patch.setattr("builtins.open", forbidden)
        patch.setattr("builtins.print", forbidden)
        patch.setattr(os, "getenv", forbidden)
        patch.setattr(ctypes, "WinDLL", forbidden, raising=False)
        exec(compile(source, str(launch.__file__), "exec"), {"__name__": "isolated_launch"})


@pytest.mark.parametrize("error", [OSError("directory unavailable"), ValueError("invalid directory")])
def test_directory_failure_is_not_a_start_refusal(tmp_path, monkeypatch, error):
    def unavailable(*args):
        raise error
    monkeypatch.setattr(launch, "resolve_log_directory", unavailable)
    kernel = Kernel()
    child = start(tmp_path, kernel)
    assert child.log_path is None and child.logging_error
    assert kernel.standard[1][0] == kernel.standard[2][0] == "NUL"
    assert any(row[0] == "resume" for row in kernel.events)
    child.close()


def test_native_create_abi_flags_exact_handle_list_environment_and_cleanup():
    seen = {}
    class DLL:
        def InitializeProcThreadAttributeList(self, pointer, count, flags, size):
            ctypes.cast(size, ctypes.POINTER(ctypes.c_size_t))[0] = 128
            return bool(pointer)
        def UpdateProcThreadAttribute(self, pointer, flags, attribute, values, size, previous, returned):
            seen['attribute'] = attribute, list(values), size
            return True
        def DeleteProcThreadAttributeList(self, pointer):
            seen['deleted'] = True
        def CreateProcessW(self, base, command, process_security, thread_security, inherit, flags, env, cwd, startup, process):
            si = launch._StartupInfoEx.from_buffer_copy(
                ctypes.cast(startup, ctypes.POINTER(launch._StartupInfoEx)).contents)
            seen['create'] = base, command.value, inherit, flags, ''.join(env), cwd, si
            result = ctypes.cast(process, ctypes.POINTER(launch._ProcessInformation)).contents
            result.pid, result.process, result.thread = 123, 10, 11
            return True
    kernel = launch._WindowsAPI.__new__(launch._WindowsAPI)
    kernel.dll = DLL()
    assert kernel.create_process('base', ['venv path', '-I', '-m', 'workflowy_mcp'], 'child cwd', {'B':'two', 'A':'λ'}, (1,2,3)) == (123,10,11)
    base, command, inherit, flags, env, cwd, si = seen['create']
    assert base == 'base' and command == '"venv path" -I -m workflowy_mcp' and inherit is True
    assert flags == launch.CREATION_FLAGS == 0x8060C
    assert si.startup.cb == ctypes.sizeof(launch._StartupInfoEx)
    assert si.startup.flags == launch.STARTF_USESTDHANDLES and si.startup.desktop is None
    assert (si.startup.stdin,si.startup.stdout,si.startup.stderr) == (1,2,3)
    assert seen['attribute'] == (launch.PROC_THREAD_ATTRIBUTE_HANDLE_LIST,[1,2,3],3*ctypes.sizeof(launch.HANDLE))
    assert env.startswith('A=λ\0B=two\0\0') and seen['deleted']


def test_poll_waits_on_actual_handle_not_still_active_code_alone():
    kernel = launch._WindowsAPI.__new__(launch._WindowsAPI)
    calls = []
    def code(handle, result):
        calls.append(handle)
        ctypes.cast(result, ctypes.POINTER(launch.DWORD))[0] = 259
        return True
    kernel.dll = SimpleNamespace(WaitForSingleObject=lambda handle, budget: 0, GetExitCodeProcess=code)
    assert kernel.poll(12345) == 259 and calls == [12345]
    kernel.dll.WaitForSingleObject = lambda handle, budget: 258
    assert kernel.poll(12345) is None and calls == [12345]


def test_windows_struct_geometry_and_same_open_file_rename_bytes():
    wide = ctypes.sizeof(ctypes.c_void_p) == 8
    assert ctypes.sizeof(launch._StartupInfoEx) == (112 if wide else 72)
    assert ctypes.sizeof(launch._ProcessInformation) == (24 if wide else 16)
    assert ctypes.sizeof(launch._SecurityAttributes) == (24 if wide else 12)
    assert launch._FileRenameInfo.name.offset == (20 if wide else 12)
    kernel = launch._WindowsAPI.__new__(launch._WindowsAPI)
    seen = []
    def rename(handle, kind, buffer, size):
        info = ctypes.cast(buffer, ctypes.POINTER(launch._FileRenameInfo)).contents
        end = launch._FileRenameInfo.name.offset + info.name_bytes
        encoded = bytes(buffer)[launch._FileRenameInfo.name.offset:end]
        seen.append((handle, kind, info.flags, info.root, info.name_bytes, encoded, bytes(buffer)[end:size]))
        return True
    kernel.dll = SimpleNamespace(SetFileInformationByHandle=rename)
    path = 'C:\\δ\\🗡️-\udcff.log'
    kernel.rename(987, path)
    assert seen == [(987, 3, 0, None, len(path.encode('utf-16-le', 'surrogatepass')),
                     path.encode('utf-16-le', 'surrogatepass'), b'\0\0')]


def test_powershell_rename_keeps_a_terminator_outside_the_counted_name():
    source = RENAME_MODULE_PATH.read_text()
    rename = source[source.index('private static bool RenameFileHandle('):source.index('private static void CloseTracked(')]
    assert 'nameOffset + nameByteCount + sizeof(char)' in rename
    assert 'Marshal.WriteInt32(buffer, 16, nameByteCount)' in rename
    assert 'Marshal.Copy(new byte[bufferSize], 0, buffer, bufferSize)' in rename


def test_windows_native_rename_path_terminator():
    """Actual API and poisoned-tail sensitivity, not an interpreter launch."""
    from windows_fixture import run_controller, scratch_root, windows_path
    from uuid import uuid4
    source = os.environ.get('NEXUS_RESTART_SOURCE_ROOT')
    if not (source and shutil.which('pwsh.exe')):
        pytest.skip('explicit native source/PowerShell unavailable')
    scratch = scratch_root('NEXUS_RESTART_TEST_SCRATCH') / ('rename-terminator-' + uuid4().hex)
    run_controller(Path(__file__).with_name('windows_launch_rename_contract.ps1'), scratch,
                   ['-SourceRoot', source, '-Scratch', windows_path(scratch)], budget=120)
    assert (scratch / 'exit-code.txt').read_text().strip() == '0', str(scratch)
    result = json.loads((scratch / 'result.json').read_text(encoding='utf-8-sig'))
    assert result['missing_terminator']['renamed'] is False and result['missing_terminator']['error'] == 123
    assert result['terminated']['renamed'] is True and result['terminated']['exact_bytes']


def test_powershell_binding_compiles_and_matches_contract_shape_without_launch():
    """Linux parse/compile/plan equivalence only, NEVER a Windows launch cell."""
    powershell = shutil.which('pwsh')
    if os.name == 'nt' or not powershell or powershell.lower().endswith('.exe'):
        pytest.skip('Linux PowerShell compile-only check unavailable; native proof is separate')
    module = Path(__file__).resolve().parents[1] / 'scripts/WorkflowyNexusDeployment.psm1'
    script = r'''
$ErrorActionPreference='Stop'
$m=Import-Module $env:NEXUS_COMPILE_MODULE -Force -PassThru
& $m {
    Initialize-NexusNativeLaunch
    $assembly = ('WorkflowyNexus.Native.NexusNativeLauncher' -as [type]).Assembly
    $native = $assembly.GetType('WorkflowyNexus.Native.NativeMethods')
    $constants = @{}
    foreach ($field in $native.GetFields([Reflection.BindingFlags]'Static,NonPublic')) {
        if ($field.IsLiteral) { $constants[$field.Name] = $field.GetRawConstantValue() }
    }
    $plan = Get-NexusNativeLaunchPlan ([pscustomobject]@{
        python_runtime_path='/allowed'; interpreter='/own venv/python.exe'; environment_path='/child'
    })
    $builder = ('WorkflowyNexus.Native.NexusNativeLauncher' -as [type]).GetMethod(
        'BuildEnvironmentBlock', [Reflection.BindingFlags]'Static,NonPublic')
    $pointer = $builder.Invoke($null, @('child venv'))
    try {
        $chars=[Collections.Generic.List[char]]::new()
        for ($index=0;;$index++) {
            $char=[Runtime.InteropServices.Marshal]::ReadInt16($pointer, $index*2)
            if ($char -eq 0 -and $chars.Count -gt 0 -and $chars[$chars.Count-1] -eq [char]0) { break }
            $chars.Add([char]$char)
        }
        $hook=@((-join $chars).Split([char]0) | Where-Object { $_ -like '__PYVENV_LAUNCHER__=*' })
    } finally { [Runtime.InteropServices.Marshal]::FreeHGlobal($pointer) }
    [pscustomobject]@{
        constants=$constants; plan=$plan; hook=$hook
        parent_hook=$env:__PYVENV_LAUNCHER__
        startup_size=[Runtime.InteropServices.Marshal]::SizeOf([type]$assembly.GetType('WorkflowyNexus.Native.NativeMethods+STARTUPINFOEXW'))
    } | ConvertTo-Json -Depth 8 -Compress
}
'''
    result = subprocess.run([powershell, '-NoProfile', '-NonInteractive', '-Command', script],
        env={**os.environ, 'NEXUS_COMPILE_MODULE':str(module), 'WORKFLOWY_LOG_DIR':'relative-logs',
             '__PYVENV_LAUNCHER__':'original-parent-hook'}, capture_output=True, text=True, timeout=45)
    assert result.returncode == 0, result.stdout + result.stderr
    data = json.loads(result.stdout)
    for name in ('DETACHED_PROCESS','CREATE_NEW_PROCESS_GROUP','CREATE_SUSPENDED',
                 'CREATE_UNICODE_ENVIRONMENT','EXTENDED_STARTUPINFO_PRESENT',
                 'STARTF_USESTDHANDLES','FILE_READ_DATA','FILE_APPEND_DATA',
                 'FILE_READ_ATTRIBUTES','SYNCHRONIZE','DELETE','PROC_THREAD_ATTRIBUTE_HANDLE_LIST'):
        assert data['constants'][name] == getattr(launch, name), name
    assert data['startup_size'] == ctypes.sizeof(launch._StartupInfoEx)
    assert data['plan']['arguments'] == ['/own venv/python.exe','-I','-m','workflowy_mcp','--transport','http']
    assert data['plan']['application_path'] == '/allowed/python.exe'
    assert data['plan']['working_directory'] == '/child'
    assert data['plan']['log_directory'] == '/child/relative-logs'
    assert data['hook'] == ['__PYVENV_LAUNCHER__=child venv']
    assert data['parent_hook'] == 'original-parent-hook'
