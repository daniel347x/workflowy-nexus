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
        "http_owner_present": _owner is not None,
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
#   comment=Records inherited append files or unchanged full-stdio pipes and both console oracles before exact-handle custody; real contention retains a live unrelated descendant while named import/setup/run faults retain their actual adoption and exit boundaries without editing protected source or replacing observed poll results.,
# ]
def install():
    """Observe HTTP, early-entry or full-stdio custody before app imports."""
    global _installed_pid
    if _installed_pid == os.getpid():
        return
    _installed_pid = os.getpid()
    if os.environ.get("D2_EXIT_MODE") == "shim":
        observe_poll()
    http = "http" in sys.argv
    full_stdio = "stdio" in sys.argv
    early_entry = os.environ.get('D2_EXIT_MODE') == 'early' and sys.argv[0] == '-m'
    if not http and not full_stdio and not early_entry:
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
           "transport": "entry" if early_entry else "http" if http else "stdio",
           "early_case": os.environ.get('D2_EARLY_CASE'), **native_console_placement()}
    if http or early_entry:
        row.update(file_graph())
    else:
        from windows_fixture_runtime import native_output_inventory
        inventory_name = native_output_inventory('early-full-stdio')
        inventory = json.loads((Path(os.environ['NEXUS_FIXTURE_SCRATCH']) / inventory_name).read_text())
        row.update(std_handles=inventory['std_handles'], streams=inventory['streams'], inventory=inventory_name)
    write_json(case / f"target-{os.getpid()}.ready.json", row)
    await_file(case / f"target-{os.getpid()}.go")
    if http or early_entry:
        os.write(1, f"U02-EXIT-FIRST-OUT:{os.getpid()}\n".encode())
        os.write(2, f"U02-EXIT-FIRST-ERR:{os.getpid()}\n".encode())
        atexit.register(late_output, case)
    else:
        atexit.register(stdio_final, case)
    if http and not early_entry and not (case / "release-guard").exists():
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
            fault = os.environ.get('D2_EARLY_CASE') if early_entry else None
            if (fault == 'daemon-import' and self.fullname == 'workflowy_mcp.daemon') or (
                    fault == 'server-import' and self.fullname == 'workflowy_mcp.server'):
                raise ImportError('U02-EARLY-FAULT-' + fault)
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
                if fault == 'lifespan':
                    def failed_setup(config):
                        os.write(2, b'U02-FAULT-ENTERED-lifespan\n')
                        raise RuntimeError('U02-EARLY-FAULT-lifespan')
                    # The protected lifespan body is unchanged. Its existing
                    # permitted setup_logging dependency raises in this fixture.
                    module.setup_logging = failed_setup
                elif fault == 'run':
                    from workflowy_mcp import daemon
                    async def failed_run(*args, **kwargs):
                        os.write(2, b'U02-FAULT-ENTERED-run\n')
                        raise RuntimeError('U02-EARLY-FAULT-run')
                    daemon.run_http_daemon_async = failed_run

    class Finder:
        def find_spec(self, fullname, path=None, target=None):
            names = {"workflowy_mcp.daemon_output", "workflowy_mcp.server"}
            if early_entry and os.environ.get('D2_EARLY_CASE') == 'daemon-import':
                names.add('workflowy_mcp.daemon')
            if fullname not in names:
                return None
            spec = importlib.machinery.PathFinder.find_spec(fullname, path, target)
            spec.loader = Loader(spec.loader, fullname)
            if fullname == "workflowy_mcp.server":
                sys.meta_path.remove(self)
            return spec

    sys.meta_path.insert(0, Finder())


# @beacon[
#   id=windows-launch-exit@early-driver,
#   role=early_driver: native early-entry exit cases,
#   slice_labels=nexus-loading-flow,mci-harness,
#   kind=ast,
#   comment=Uses the real binding and package entry with separate authoritative test-runtime roots; real owned guard-path and exclusive occupied-port conditions remain distinct from injected setup/run dependencies while actual handles codes diagnostics and finalization remain native facts.,
# ]
def early_driver():
    """Actual binding/entry exits; distinguish OS conditions from injected faults."""
    from workflowy_mcp.daemon_launch import launch_daemon
    case = Path(os.environ['D2_EXIT_CASE_ROOT'])
    selections = [('help', ['--help'], 0), ('arguments', ['--u02-invalid-argument'], 2),
                  ('daemon-import', ['--transport', 'http'], 1),
                  ('server-import', ['--transport', 'http'], 1),
                  ('guard-unavailable', ['--transport', 'http'], 74),
                  ('lifespan', ['--transport', 'http'], 1), ('run', ['--transport', 'http'], 1),
                  ('occupied-port', ['--transport', 'http'], 3)]
    selected = os.environ.get('D2_EXIT_SELECTION', 'help,arguments,daemon-import,server-import').split(',')
    assert len(selected) == len(set(selected)) and set(selected) <= {row[0] for row in selections}
    selections = [row for row in selections if row[0] in selected]
    results = []
    for name, arguments, expected in selections:
        argv = [sys.executable, '-m', 'workflowy_mcp', *arguments]
        # The test-runtime override outranks ordinary job-root configuration.
        # Each selected target gets its own root so a deliberate guard-path
        # fault cannot contaminate a later, unrelated failure scenario.
        environment = {**os.environ, 'D2_EARLY_CASE': name,
                       'WORKFLOWY_MCP_TEST_RUNTIME_DIR': str(case / ('runtime-' + name))}
        if name == 'guard-unavailable':
            from workflowy_mcp import carto_job_governance as gov
            from workflowy_mcp.config import get_server_config
            from workflowy_mcp.coherence.paths import writer_lock_path
            isolated_jobs = case / 'unavailable-jobs'
            previous = os.environ.get('CARTOGRAPHER_JOBS_DIR')
            previous_runtime = os.environ.get('WORKFLOWY_MCP_TEST_RUNTIME_DIR')
            os.environ['CARTOGRAPHER_JOBS_DIR'] = str(isolated_jobs)
            os.environ['WORKFLOWY_MCP_TEST_RUNTIME_DIR'] = environment['WORKFLOWY_MCP_TEST_RUNTIME_DIR']
            try:
                api = get_server_config(reload=True).get_api_config()
                scope = gov.derive_account_scope_id(api.base_url, api.api_key.get_secret_value())
                blocked = writer_lock_path(scope)
                assert blocked.is_relative_to(case), blocked
                blocked.mkdir(parents=True, exist_ok=False)
                write_json(case / 'guard-unavailable-condition.json', {
                    'path': str(blocked), 'is_directory': blocked.is_dir(), 'created_before_target': True,
                    'condition': 'real writer.lock open cannot open an owned directory as a file'})
            finally:
                if previous is None:
                    os.environ.pop('CARTOGRAPHER_JOBS_DIR', None)
                else:
                    os.environ['CARTOGRAPHER_JOBS_DIR'] = previous
                if previous_runtime is None:
                    os.environ.pop('WORKFLOWY_MCP_TEST_RUNTIME_DIR', None)
                else:
                    os.environ['WORKFLOWY_MCP_TEST_RUNTIME_DIR'] = previous_runtime
            environment['CARTOGRAPHER_JOBS_DIR'] = str(isolated_jobs)
        occupied = None
        if name == 'occupied-port':
            import socket
            occupied = socket.socket()
            occupied.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
            occupied.bind(('127.0.0.1', 0))
            occupied.listen()
            port = occupied.getsockname()[1]
            assert port not in {8765, 8766}
            environment['WORKFLOWY_MCP_HTTP_PORT'] = str(port)
            write_json(case / 'occupied-port-condition.json', {
                'holder_pid': os.getpid(), 'address': occupied.getsockname(),
                'socket_handle': occupied.fileno(), 'exclusive': True,
                'created_before_target': True, 'source': 'real owned Winsock listener'})
        child = launch_daemon(sys._base_executable, sys.executable, argv, env=environment)
        try:
            deadline = time.monotonic() + 120
            while (code := child.poll()) is None:
                if time.monotonic() >= deadline:
                    raise AssertionError('early-entry fixture observation budget exceeded')
                time.sleep(.02)
            results.append({'case': name, 'pid': child.pid, 'argv': argv, 'expected_exit': expected,
                'actual_exit': code, 'actual_process_handle': child._process,
                'path': child.log_path, 'logging_error': child.logging_error})
            write_json(case / 'early-results.json', results)
            assert code == expected, results[-1]
        finally:
            child.close()
            if occupied is not None:
                occupied.close()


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
#   comment=Runs the actual own-venv shim or full-stdio entry with private protocol pipes and exact stdout; replacement callers may explicitly retry only typed restarting not-sent after observing real readiness while retaining every refused reply; EOF and actual daemon drain remain separate.,
# ]
def shim_driver(transport="shim", *, retry_not_sent=False):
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
            ping_replies = []
            while True:
                call_id = 3 + len(ping_replies)
                request({"jsonrpc": "2.0", "id": call_id, "method": "tools/call", "params": {
                    "name": "system", "arguments": {"verb": "ping", "params": {}}}})
                ping = reply(call_id)
                ping_replies.append(ping)
                if not ping["result"].get("isError"):
                    break
                assert retry_not_sent and is_not_sent_restarting(ping), ping
                # This is the TEST client's explicit safe not-sent retry, not a
                # shim replay, new product delay or suppression of the reply.
                from windows_launch_graph_fixture import wait_ready
                wait_ready()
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
            "ping_replies": ping_replies, "safe_not_sent_retries": len(ping_replies) - 1,
            "stdout_bytes": len(output), "stdout_lfs": output.count(b"\n"),
            "stdout_sha256": hashlib.sha256(output).hexdigest(), "messages": len(messages),
        })


def is_not_sent_restarting(reply):
    result = reply.get('result', {})
    error = result.get('structuredContent', {}).get('error', {})
    return (result.get('isError') is True and error.get('code') == 'restarting'
        and error.get('outcome') == 'not_sent' and error.get('retryable') is True)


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


# Injected early dependencies keep every traceback route whole: each emission
# carries a complete "Traceback (most recent call last):" block ending in the
# terminal exception line. The counts pin the observed route multiplicity so a
# truncated, orphaned or duplicated route can no longer pass this oracle.
EARLY_TRACEBACK_ROUTES = {"lifespan": 1, "run": 1}


def _traceback_blocks(data):
    """Split canonical bytes into whole traceback blocks with their spans."""
    header = b"Traceback (most recent call last):"
    blocks = []
    start = data.find(header)
    while start >= 0:
        end = data.find(header, start + len(header))
        blocks.append((start, len(data) if end < 0 else end))
        start = end
    return blocks


def verify_early_case(root, names=None):
    """Exact selected exit dispositions, not a complete exit table."""
    result = json.loads((root / 'result.json').read_text(encoding='utf-8-sig'))
    assert result['mode'] == 'early' and result['caller_exit_code'] == 0
    expected = {'help': (0, b'usage: workflowy-mcp', False),
        'arguments': (2, b'error: unrecognized arguments: --u02-invalid-argument', False),
        'daemon-import': (1, b'ImportError: U02-EARLY-FAULT-daemon-import', False),
        'server-import': (1, b'ImportError: U02-EARLY-FAULT-server-import', True),
        'guard-unavailable': (74, b'FATAL: cannot acquire the Workflowy writer guard at ', True),
        'lifespan': (1, b'RuntimeError: U02-EARLY-FAULT-lifespan', True),
        'run': (1, b'RuntimeError: U02-EARLY-FAULT-run', True),
        'occupied-port': (3, b'error while attempting to bind on address', True)}
    names = names or ('help', 'arguments', 'daemon-import', 'server-import')
    assert set(names) <= set(expected) and len(names) == len(set(names))
    expected = {name: value for name, value in expected.items() if name in names}
    assert len(result['targets']) == len(expected)
    actual = {row['early_case']: row for row in result['targets']}
    assert set(actual) == set(expected)
    launch_rows = json.loads((root / 'early-results.json').read_text())
    assert {row['case'] for row in launch_rows} == set(expected)
    if 'occupied-port' in names:
        condition = json.loads((root / 'occupied-port-condition.json').read_text())
        assert condition['exclusive'] and condition['created_before_target']
        assert condition['holder_pid'] not in {row['pid'] for row in result['targets']}
        assert condition['address'][0] == '127.0.0.1' and condition['address'][1] not in {0, 8765, 8766}
    totals = []
    for name, (code, diagnostic, adopted) in expected.items():
        target = actual[name]
        pid = target['pid']
        assert target['exit_code'] == code and target['actual_handle_observation']
        launch = next(row for row in launch_rows if row['case'] == name)
        assert launch['pid'] == pid and launch['actual_exit'] == code and launch['actual_process_handle']
        assert not launch['logging_error'] and target['post_exit_file_released']
        early = json.loads((root / f'target-{pid}.ready.json').read_text())
        assert early['console_oracles']['no_console'] and not early['server_imported'] and not early['output_imported']
        channels = early['channels']
        assert channels['stdout']['file_id_hex'] == channels['stderr']['file_id_hex']
        assert all(row['granted_access'] & 4 and not row['granted_access'] & 2 for row in channels.values())
        assert early['read_lifetime_handles'] and early['delete_file_error'] == 32
        late = json.loads((root / f'late-{pid}.json').read_text())
        assert late['entered'] and late['console_oracles']['no_console']
        assert late['http_owner_present'] == adopted and late['managed_retired'] == adopted
        assert (root / f'adopted-{pid}.json').exists() == adopted
        data = (root / f'canonical-{pid}.bin').read_bytes()
        injected_dependency = name in {'lifespan', 'run'}
        if injected_dependency:
            # Preserve every existing traceback route; each must remain a whole
            # block (header + frames + terminal line) at the pinned multiplicity.
            routes = EARLY_TRACEBACK_ROUTES[name]
            blocks = _traceback_blocks(data)
            carrying = [span for span in blocks if diagnostic in data[span[0]:span[1]]]
            assert data.count(diagnostic) == routes, (name, data.count(diagnostic), routes)
            assert len(carrying) == routes, (name, len(carrying), routes)
            for start, end in carrying:
                block = data[start:end]
                assert block.count(b'  File "') >= 1, (name, block)
                # The complete route ends at its terminal exception line; ordinary
                # canonical late-finalization bytes may follow that line.
                assert diagnostic.rstrip() in block.splitlines(), (name, block)
            assert data.count(b"Traceback (most recent call last):") >= routes
            assert data.count(f'U02-FAULT-ENTERED-{name}\n'.encode()) == 1
        else:
            assert data.count(diagnostic) == 1, (name, diagnostic, data)
        for marker in (f'U02-EXIT-FIRST-OUT:{pid}\n', f'U02-EXIT-FIRST-ERR:{pid}\n', f'U02-EXIT-LATE:{pid}\n'):
            assert data.count(marker.encode()) == 1
        totals.append({'case': name, 'pid': pid, 'expected_exit': code, 'actual_exit': target['exit_code'],
            'bytes': len(data), 'physical_lfs': data.count(b'\n'), 'sha256': hashlib.sha256(data).hexdigest(),
            'diagnostic': diagnostic.decode(), 'diagnostic_expected': None if injected_dependency else 1,
            'diagnostic_actual': data.count(diagnostic),
            'diagnostic_route_multiplicity': EARLY_TRACEBACK_ROUTES[name] if injected_dependency else 'one',
            'traceback_blocks_whole': len(_traceback_blocks(data)) if injected_dependency else None,
            'injected_dependency_entered_expected': 1 if injected_dependency else None,
            'injected_dependency_entered_actual': data.count(f'U02-FAULT-ENTERED-{name}\n'.encode()) if injected_dependency else None,
            'http_adopted': adopted})
    return {'cases': totals}


if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).parent))
    if sys.argv[1] == "held-child":
        held_child()
