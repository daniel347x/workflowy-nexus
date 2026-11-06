"""TEST ONLY: actual Start/shim busy exits, protocol bytes and owned witnesses.

The private venv imports this after the shared record-first runtime. No product
source, launch argument, standard handle or guard behavior is replaced. The
only launch observer calls the real descriptor poll and records its answer.
"""
from __future__ import annotations

import atexit
import hashlib
import json
import os
from pathlib import Path
import sys
import time

_installed_pid = None
_owner = None


def write_json(path, value):
    temporary = path.with_suffix(path.suffix + ".tmp")
    temporary.write_text(json.dumps(value, indent=2), encoding="utf-8")
    temporary.replace(path)


def await_file(path, budget=120):
    """Bound only a fixture observation, never production work or shutdown."""
    deadline = time.monotonic() + budget
    while not path.exists():
        if time.monotonic() >= deadline:
            raise AssertionError(f"fixture file did not arrive: {path}")
        time.sleep(.02)


def late_output(case):
    from windows_fixture_runtime import native_console_placement
    os.write(2, f"U02-EXIT-LATE:{os.getpid()}\n".encode())
    write_json(case / f"late-{os.getpid()}.json", {
        "pid": os.getpid(), "entered": True,
        "managed_retired": _owner is not None and _owner._finalized and not _owner.file_thread.is_alive(),
        **native_console_placement(),
    })


def stdio_final(case):
    """Observe ordinary full-stdio finalization without emitting protocol bytes."""
    from windows_fixture_runtime import native_console_placement
    from workflowy_mcp.daemon_output import current_output_owner
    write_json(case / f"stdio-final-{os.getpid()}.json", {
        "pid": os.getpid(), "entered": True, "http_owner_absent": current_output_owner() is None,
        **native_console_placement(),
    })


def observe_poll():
    """Observe the actual Windows descriptor without replacing its result."""
    from workflowy_mcp.daemon_launch import LaunchDescriptor
    original = LaunchDescriptor.poll
    sequence = 0

    def poll(self):
        nonlocal sequence
        code = original(self)
        case = Path(os.environ["D2_EXIT_CASE_ROOT"])
        write_json(case / f"shim-poll-{os.getpid()}-{sequence:05}.json", {
            "caller_pid": os.getpid(), "target_pid": self.pid, "code": code,
            "actual_process_handle": self._process, "original_poll_called": True,
            "log_path": self.log_path, "logging_error": self.logging_error,
            "qpc": time.perf_counter(),
        })
        sequence += 1
        return code

    LaunchDescriptor.poll = poll


# @beacon[
#   id=windows-launch-exit@install,
#   role=install: private actual-interpreter exit and protocol fixture,
#   slice_labels=nexus-loading-flow,mci-harness,
#   kind=ast,
#   comment=Records inherited HTTP append files or unchanged full-stdio protocol pipes and both console oracles before imports then awaits exact-handle custody; real guard contention yields exit 75 beside a held unrelated descendant while full stdio never adopts an HTTP owner; external upstream hooks and poll observations do not replace product results.,
# ]
def install():
    """Observe HTTP exit custody or full-stdio isolation before app imports."""
    global _installed_pid
    if _installed_pid == os.getpid():
        return
    _installed_pid = os.getpid()
    if os.environ.get("D2_EXIT_MODE") == "shim":
        observe_poll()
    http = "http" in sys.argv
    full_stdio = "stdio" in sys.argv
    if not http and not full_stdio:
        return
    import importlib.abc
    import importlib.machinery
    import subprocess
    from windows_fixture_runtime import native_console_placement
    from windows_output_qualification import file_graph

    case = Path(os.environ["D2_EXIT_CASE_ROOT"])
    row = {"pid": os.getpid(), "parent_pid": os.getppid(), "argv": sys.argv,
           "executable": sys.executable, "base_executable": sys._base_executable,
           "prefix": sys.prefix, "cwd": os.getcwd(), "python": sys.version,
           "server_imported": "workflowy_mcp.server" in sys.modules,
           "output_imported": "workflowy_mcp.daemon_output" in sys.modules,
           "transport": "http" if http else "stdio", **native_console_placement()}
    if http:
        row.update(file_graph())
    else:
        from windows_fixture_runtime import native_output_inventory
        inventory_name = native_output_inventory('early-full-stdio')
        inventory = json.loads((Path(os.environ['NEXUS_FIXTURE_SCRATCH']) / inventory_name).read_text())
        row.update(std_handles=inventory['std_handles'], streams=inventory['streams'], inventory=inventory_name)
    write_json(case / f"target-{os.getpid()}.ready.json", row)
    await_file(case / f"target-{os.getpid()}.go")
    if http:
        os.write(1, f"U02-EXIT-FIRST-OUT:{os.getpid()}\n".encode())
        os.write(2, f"U02-EXIT-FIRST-ERR:{os.getpid()}\n".encode())
        atexit.register(late_output, case)
    else:
        atexit.register(stdio_final, case)
    if http and not (case / "release-guard").exists():
        # This is an unrelated fixture child, not accepted product work. It
        # remains alive past the actual failing interpreter's exit. The real
        # base is detached; explicit NUL slots and close_fds exclude daemon logs.
        child = subprocess.Popen(
            [sys._base_executable, "-B", "-I", __file__, "held-child"],
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            close_fds=True, creationflags=subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP,
            env={**os.environ, "D2_EXIT_TARGET_PID": str(os.getpid())},
        )
        await_file(case / f"held-{child.pid}.json")

    class Loader:
        def __init__(self, wrapped, fullname):
            self.wrapped, self.fullname = wrapped, fullname

        def create_module(self, spec):
            return self.wrapped.create_module(spec)

        def exec_module(self, module):
            self.wrapped.exec_module(module)
            if self.fullname == "workflowy_mcp.daemon_output":
                original = module.install_daemon_output

                def adopted():
                    global _owner
                    _owner = original()
                    write_json(case / f"adopted-{os.getpid()}.json", {
                        "pid": os.getpid(), "capture_errors": _owner.capture_errors,
                        "server_imported": "workflowy_mcp.server" in sys.modules,
                        **native_console_placement(),
                    })
                    return _owner

                module.install_daemon_output = adopted
            else:
                from windows_fixture_hooks import configure
                configure(module, Path(os.environ["NEXUS_FIXTURE_SCRATCH"]))

    class Finder:
        def find_spec(self, fullname, path=None, target=None):
            if fullname not in {"workflowy_mcp.daemon_output", "workflowy_mcp.server"}:
                return None
            spec = importlib.machinery.PathFinder.find_spec(fullname, path, target)
            spec.loader = Loader(spec.loader, fullname)
            if fullname == "workflowy_mcp.server":
                sys.meta_path.remove(self)
            return spec

    sys.meta_path.insert(0, Finder())


def guard_holder():
    """Acquire the real configured OS guard, then exit naturally on release."""
    from workflowy_mcp.config import get_server_config
    from workflowy_mcp.server_bootstrap import acquire_single_writer_guard
    case = Path(os.environ["D2_EXIT_CASE_ROOT"])
    guard = acquire_single_writer_guard(get_server_config(reload=True))
    write_json(case / "guard-ready.json", {"pid": os.getpid(), "path": str(guard.path)})
    await_file(case / "release-guard")


def held_child():
    """Record exact ownership, console facts and file IDs before waiting."""
    from windows_fixture_runtime import install as record_owner, native_output_inventory
    record_owner()
    case = Path(os.environ["D2_EXIT_CASE_ROOT"])
    inventory_path = Path(os.environ["NEXUS_FIXTURE_SCRATCH"]) / native_output_inventory("held-unrelated-child")
    inventory = json.loads(inventory_path.read_text())
    import ctypes
    from ctypes import wintypes as w
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.GetFileInformationByHandleEx.argtypes = [w.HANDLE, ctypes.c_int, ctypes.c_void_p, w.DWORD]
    kernel.GetFileInformationByHandleEx.restype = w.BOOL
    identities = []
    for item in inventory["process_handles"]:
        identity = ctypes.create_string_buffer(24)
        if kernel.GetFileInformationByHandleEx(item["handle"], 18, identity, len(identity)):
            identities.append(identity.raw.hex())
    write_json(case / f"held-{os.getpid()}.json", {
        "pid": os.getpid(), "parent_pid": os.getppid(),
        "target_pid": int(os.environ["D2_EXIT_TARGET_PID"]),
        "file_ids": identities, "inventory": inventory_path.name,
        "console_oracles": inventory["console_oracles"],
        "station": inventory["station"], "desktop": inventory["desktop"],
    })
    await_file(case / "release-held")


# @beacon[
#   id=windows-launch-exit@shim-protocol-driver,
#   role=shim_driver: actual native shim or full-stdio protocol client,
#   slice_labels=nexus-loading-flow,mci-harness,
#   kind=ast,
#   comment=Runs the actual own-venv shim or explicit full-stdio entry with private MCP pipes inside containment; preserves every stdout byte and requires initialize catalog and ping replies with no diagnostics; EOF ends full stdio normally while the shim's daemon is separately drained through its actual handle.,
# ]
def shim_driver(transport="shim"):
    """A native protocol client, not an HTTP output capture or product starter."""
    import subprocess
    case = Path(os.environ["D2_EXIT_CASE_ROOT"])
    command = [sys.executable, "-B", "-m", "workflowy_mcp"]
    extra = {}
    if transport == 'stdio':
        command += ['--transport', 'stdio']
        # Test-only direct manual full-stdio entry. This does not alter any
        # product HTTP flags or claim the venv stub as an actual interpreter.
        extra = {'executable': sys._base_executable,
                 'env': {**os.environ, '__PYVENV_LAUNCHER__': sys.executable}}
    prefix = 'shim' if transport == 'shim' else 'stdio'
    write_json(case / f"{prefix}-command.json", {"argv": command, "cwd": os.getcwd(), "venv": sys.prefix,
        "fixture_application_path": extra.get('executable'), "transport": transport})
    with (case / f"{prefix}.stderr.log").open("wb") as err:
        child = subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=err,
            close_fds=True, creationflags=(subprocess.CREATE_NO_WINDOW if transport == 'shim' else subprocess.DETACHED_PROCESS)
                | subprocess.CREATE_NEW_PROCESS_GROUP, **extra)
        raw = []

        def request(value):
            child.stdin.write(json.dumps(value).encode() + b"\n")
            child.stdin.flush()

        def reply(expected):
            while True:
                line = child.stdout.readline()
                raw.append(line)
                (case / f"{prefix}.stdout.bin").write_bytes(b"".join(raw))
                if not line:
                    raise AssertionError("actual native shim ended before a protocol reply")
                value = json.loads(line)
                assert value.get("jsonrpc") == "2.0", value
                if value.get("id") == expected:
                    assert "error" not in value, value
                    return value

        try:
            request({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {
                "protocolVersion": "2025-03-26", "capabilities": {},
                "clientInfo": {"name": "U02-native-shim-exit", "version": "1"}}})
            initialized = reply(1)
            request({"jsonrpc": "2.0", "method": "notifications/initialized"})
            request({"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}})
            catalog = reply(2)
            assert catalog["result"]["tools"]
            request({"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {
                "name": "system", "arguments": {"verb": "ping", "params": {}}}})
            ping = reply(3)
            assert not ping["result"].get("isError"), ping
        finally:
            child.stdin.close()
        remainder = child.stdout.read()
        raw.append(remainder)
        output = b"".join(raw)
        (case / f"{prefix}.stdout.bin").write_bytes(output)
        code = child.wait(timeout=60)
        assert code == 0, code
        messages = [json.loads(line) for line in output.splitlines()]
        assert messages and all(row.get("jsonrpc") == "2.0" for row in messages)
        write_json(case / "protocol-result.json", {
            "shim_launcher_pid": child.pid if transport == 'shim' else None, "shim_exit_code": code,
            "protocol_target_pid": child.pid, "transport": transport,
            "initialized": initialized, "catalog_size": len(catalog["result"]["tools"]), "ping": ping,
            "stdout_bytes": len(output), "stdout_lfs": output.count(b"\n"),
            "stdout_sha256": hashlib.sha256(output).hexdigest(), "messages": len(messages),
        })


def verify_exit_case(root):
    """Independent saved-evidence oracle; no imports or live observations."""
    result = json.loads((root / "result.json").read_text(encoding="utf-8-sig"))
    targets = result["targets"]
    first = targets[0]
    assert first["exit_code"] == 75 and first["actual_handle_observation"]
    assert first["held_descendant_alive_at_exit"] and first["guard_holder_alive_at_exit"]
    assert first["pid"] != result["caller_pid"]
    mode = result["mode"]
    if mode == "start":
        assert result["caller_exit_code"] == 1 and len(targets) == 1
        progress = (root / "start-caller.stderr.log").read_text(encoding="utf-8-sig", errors="replace")
        assert "exited 75 before listening" in progress
    else:
        assert mode == "shim" and result["caller_exit_code"] == 0 and len(targets) == 2
        assert targets[1]["exit_code"] == 0 and targets[1]["actual_handle_observation"]
        assert result["shim_observed_75"]
        polls = [json.loads(path.read_text()) for path in root.glob('shim-poll-*.json')]
        busy_polls = [row for row in polls if row['target_pid'] == first['pid'] and row['code'] == 75]
        assert busy_polls and all(row['original_poll_called'] and row['actual_process_handle'] for row in busy_polls)
        assert all(row['caller_pid'] != first['pid'] for row in busy_polls)
        protocol = json.loads((root / "protocol-result.json").read_text())
        output = (root / "shim.stdout.bin").read_bytes()
        assert len(output) == protocol["stdout_bytes"] and output.count(b"\n") == protocol["stdout_lfs"]
        assert hashlib.sha256(output).hexdigest() == protocol["stdout_sha256"]
        assert protocol["catalog_size"] > 0 and protocol["shim_exit_code"] == 0
        assert all(json.loads(line).get("jsonrpc") == "2.0" for line in output.splitlines())
    totals = []
    for target in targets:
        pid = target["pid"]
        early = json.loads((root / f"target-{pid}.ready.json").read_text())
        assert early["pid"] == pid and early["console_oracles"]["no_console"]
        oracle = early["console_oracles"]
        assert oracle["get_console_process_list_count"] == 0 and oracle["get_console_process_list_error"] == 6
        assert not oracle["fresh_conout_opened"] and oracle["fresh_conout_error"] in {2, 6}
        assert not early["server_imported"] and not early["output_imported"]
        channels = early["channels"]
        assert channels["stdout"]["handle"] != channels["stderr"]["handle"]
        assert channels["stdout"]["file_id_hex"] == channels["stderr"]["file_id_hex"]
        assert all(row["granted_access"] & 4 and not row["granted_access"] & 2 for row in channels.values())
        assert early["read_lifetime_handles"] and early["delete_file_error"] == 32
        assert target["post_exit_file_released"]
        late = json.loads((root / f"late-{pid}.json").read_text())
        assert late["entered"] and late["managed_retired"] and late["console_oracles"]["no_console"]
        adopted = json.loads((root / f"adopted-{pid}.json").read_text())
        assert not adopted["capture_errors"] and not adopted["server_imported"]
        data = (root / f"canonical-{pid}.bin").read_bytes()
        rows = []
        for marker in (f"U02-EXIT-FIRST-OUT:{pid}\n", f"U02-EXIT-FIRST-ERR:{pid}\n", f"U02-EXIT-LATE:{pid}\n"):
            encoded = marker.encode()
            actual = data.count(encoded)
            assert actual == 1, (pid, marker, actual)
            rows.append({"marker": marker, "expected": 1, "actual": actual, "bytes": len(encoded),
                         "lfs": encoded.count(b"\n"), "sha256": hashlib.sha256(encoded).hexdigest()})
        expected_busy = int(target is first)
        actual_busy = data.count(b"FATAL: another Workflowy full server already holds '")
        assert actual_busy == expected_busy
        totals.append({"pid": pid, "bytes": len(data), "physical_lfs": data.count(b"\n"),
                       "sha256": hashlib.sha256(data).hexdigest(), "marker_rows": rows,
                       "busy_diagnostic_expected": expected_busy, "busy_diagnostic_actual": actual_busy})
    held = json.loads(next(root.glob("held-*.json")).read_text())
    assert held["target_pid"] == first["pid"] and held["parent_pid"] == first["pid"]
    early = json.loads((root / f"target-{first['pid']}.ready.json").read_text())
    assert early["channels"]["stderr"]["file_id_hex"] not in held["file_ids"]
    assert held["console_oracles"]["no_console"] and result["held_exit_code"] == 0
    return {"mode": mode, "canonical_files": totals}


def verify_stdio_case(root):
    """Independent full-stdio stdout/actual-exit oracle, not HTTP capture proof."""
    result = json.loads((root / 'result.json').read_text(encoding='utf-8-sig'))
    assert result['mode'] == 'stdio' and result['caller_exit_code'] == 0
    assert len(result['targets']) == 1
    target = result['targets'][0]
    assert target['exit_code'] == 0 and target['actual_handle_observation']
    early = json.loads((root / f"target-{target['pid']}.ready.json").read_text())
    assert early['transport'] == 'stdio' and not early['server_imported'] and not early['output_imported']
    assert early['console_oracles']['no_console'] and early['std_handles']['stdout']['file_type'] == 3
    final = json.loads((root / f"stdio-final-{target['pid']}.json").read_text())
    assert final['entered'] and final['http_owner_absent'] and final['console_oracles']['no_console']
    assert not list(root.glob('adopted-*.json'))
    protocol = json.loads((root / 'protocol-result.json').read_text())
    assert protocol['protocol_target_pid'] == target['pid'] and protocol['transport'] == 'stdio'
    assert protocol['shim_exit_code'] == 0 and protocol['catalog_size'] > 0
    output = (root / 'stdio.stdout.bin').read_bytes()
    assert len(output) == protocol['stdout_bytes'] and output.count(b'\n') == protocol['stdout_lfs']
    assert hashlib.sha256(output).hexdigest() == protocol['stdout_sha256']
    messages = [json.loads(line) for line in output.splitlines()]
    assert len(messages) == protocol['messages'] and all(row.get('jsonrpc') == '2.0' for row in messages)
    assert {row.get('id') for row in messages} >= {1, 2, 3}
    stderr = (root / 'stdio.stderr.log').read_bytes()
    return {'pid': target['pid'], 'exit_code': target['exit_code'], 'stdout_bytes': len(output),
        'stdout_lfs': output.count(b'\n'), 'stdout_sha256': hashlib.sha256(output).hexdigest(),
        'stderr_bytes': len(stderr), 'stderr_lfs': stderr.count(b'\n'), 'stderr_sha256': hashlib.sha256(stderr).hexdigest(),
        'messages': len(messages), 'catalog_size': protocol['catalog_size'], 'http_owner_absent': True,
        'legacy_file_routes_unchanged': [{'path': path.name, 'bytes': len(path.read_bytes()),
            'sha256': hashlib.sha256(path.read_bytes()).hexdigest()}
            for path in sorted((root / 'logs').glob('workflowy-mcp-server-*.log'))]}


if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).parent))
    if sys.argv[1] == "held-child":
        held_child()
