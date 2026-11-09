"""Portable oracle sensitivity and separate actual contained Start/shim cells."""
import hashlib
import json
import os
from pathlib import Path
import shutil
from uuid import uuid4

import pytest

from windows_launch_exit_fixture import verify_exit_case, verify_stdio_case, verify_early_case


def synthetic_case(root, mode="start"):
    """Saved-evidence model only; never a Windows/process qualification."""
    target = {"pid": 10, "exit_code": 75, "actual_handle_observation": True,
              "held_descendant_alive_at_exit": True, "guard_holder_alive_at_exit": True,
              "post_exit_file_released": True}
    result = {"mode": mode, "targets": [target], "caller_pid": 20,
              "caller_exit_code": 1 if mode == "start" else 0, "held_exit_code": 0,
              "shim_observed_75": mode == "shim"}
    if mode == "shim":
        result["targets"].append({"pid": 11, "exit_code": 0, "actual_handle_observation": True, "post_exit_file_released": True})
        (root / 'shim-poll-20-00000.json').write_text(json.dumps({'caller_pid': 20, 'target_pid': 10,
            'code': 75, 'original_poll_called': True, 'actual_process_handle': 100}))
        output = b'{"jsonrpc":"2.0","id":1,"result":{}}\n'
        (root / "shim.stdout.bin").write_bytes(output)
        (root / "protocol-result.json").write_text(json.dumps({"stdout_bytes": len(output),
            "stdout_lfs": 1, "stdout_sha256": hashlib.sha256(output).hexdigest(), "catalog_size": 3, "shim_exit_code": 0}))
    (root / "result.json").write_text(json.dumps(result))
    (root / "start-caller.stderr.log").write_text("NEXUS eeee exited 75 before listening on private port")
    oracle = {"no_console": True, "get_console_process_list_count": 0, "get_console_process_list_error": 6,
              "fresh_conout_opened": False, "fresh_conout_error": 6}
    for index, item in enumerate(result["targets"]):
        pid = item["pid"]
        early = {"pid": pid, "console_oracles": oracle, "server_imported": False, "output_imported": False,
            "channels": {"stdout": {"handle": 1, "file_id_hex": "file", "granted_access": 4},
                         "stderr": {"handle": 2, "file_id_hex": "file", "granted_access": 4}},
            "read_lifetime_handles": [3], "delete_file_error": 32}
        (root / f"target-{pid}.ready.json").write_text(json.dumps(early))
        (root / f"late-{pid}.json").write_text(json.dumps({"entered": True, "managed_retired": True, "console_oracles": oracle}))
        (root / f"adopted-{pid}.json").write_text(json.dumps({"capture_errors": [], "server_imported": False}))
        data = f"U02-EXIT-FIRST-OUT:{pid}\nU02-EXIT-FIRST-ERR:{pid}\nU02-EXIT-LATE:{pid}\n".encode()
        if index == 0:
            data += b"FATAL: another Workflowy full server already holds 'private'\n"
        (root / f"canonical-{pid}.bin").write_bytes(data)
    (root / "held-30.json").write_text(json.dumps({"pid": 30, "parent_pid": 10, "target_pid": 10,
        "file_ids": [], "console_oracles": oracle}))


@pytest.mark.parametrize("mode", ["start", "shim"])
def test_exit_oracle_accepts_only_its_complete_saved_scope(tmp_path, mode):
    synthetic_case(tmp_path, mode)
    result = verify_exit_case(tmp_path)
    assert len(result["canonical_files"]) == (1 if mode == "start" else 2)


@pytest.mark.parametrize("fault", ["wrapper-code", "wrong-code", "child-dead", "no-handle", "console",
    "fresh-conout", "one-file", "overwrite-right", "no-lifetime", "no-late", "missing-byte",
    "duplicate-byte", "lost-diagnostic", "child-inherits-log", "shim-no-retry", "poll-not-actual", "protocol-pollution"])
def test_exit_oracle_rejects_independent_corruptions(tmp_path, fault):
    mode = "shim" if fault in {"shim-no-retry", "poll-not-actual", "protocol-pollution"} else "start"
    synthetic_case(tmp_path, mode)
    result = json.loads((tmp_path / "result.json").read_text())
    early = json.loads((tmp_path / "target-10.ready.json").read_text())
    first = result["targets"][0]
    if fault == "wrapper-code":
        first["pid"] = result["caller_pid"] = 10
    elif fault == "wrong-code":
        first["exit_code"] = 1
    elif fault == "child-dead":
        first["held_descendant_alive_at_exit"] = False
    elif fault == "no-handle":
        first["actual_handle_observation"] = False
    elif fault == "console":
        early["console_oracles"]["get_console_process_list_count"] = 1
    elif fault == "fresh-conout":
        early["console_oracles"]["fresh_conout_opened"] = True
    elif fault == "one-file":
        early["channels"]["stderr"]["file_id_hex"] = "different"
    elif fault == "overwrite-right":
        early["channels"]["stdout"]["granted_access"] |= 2
    elif fault == "no-lifetime":
        early["read_lifetime_handles"] = []
    elif fault == "no-late":
        (tmp_path / "late-10.json").write_text(json.dumps({"entered": False}))
    elif fault in {"missing-byte", "duplicate-byte", "lost-diagnostic"}:
        path = tmp_path / "canonical-10.bin"
        data = path.read_bytes()
        marker = b"U02-EXIT-FIRST-OUT:10\n"
        if fault == "lost-diagnostic":
            data = data.replace(b"FATAL: another Workflowy full server already holds '", b"muted")
        else:
            data = data.replace(marker, b"" if fault == "missing-byte" else marker * 2)
        path.write_bytes(data)
    elif fault == "child-inherits-log":
        path = tmp_path / "held-30.json"
        held = json.loads(path.read_text());held["file_ids"] = ["file"]
        path.write_text(json.dumps(held))
    elif fault == "shim-no-retry":
        result["shim_observed_75"] = False
    elif fault == "poll-not-actual":
        path = tmp_path / 'shim-poll-20-00000.json'
        poll = json.loads(path.read_text());poll['original_poll_called'] = False
        path.write_text(json.dumps(poll))
    elif fault == "protocol-pollution":
        (tmp_path / "shim.stdout.bin").write_bytes(b"daemon diagnostic\n")
    (tmp_path / "result.json").write_text(json.dumps(result))
    (tmp_path / "target-10.ready.json").write_text(json.dumps(early))
    with pytest.raises(AssertionError):
        verify_exit_case(tmp_path)


def test_public_start_wrapper_restores_private_environment_after_registration():
    """Source geometry control; actual readback is a separate native assertion."""
    source = Path(__file__).with_name('windows_launch_exit_contract.ps1').read_text()
    branch = source[source.index("if($Mode -eq 'start') {"):source.index("-Phase 'start-caller'", source.index("if($Mode -eq 'start') {"))]
    assert 'foreach($entry in Get-ChildItem Env:WORKFLOWY_*)' in branch
    registration = branch.index("Get-NexusFixtureRegistrationCommand 'start-caller' -ConsoleWitness")
    restore = branch.index('[Environment]::SetEnvironmentVariable(`$name,[string]`$values[`$name]')
    readback = branch.index("[IO.File]::WriteAllText('$readback'")
    public = branch.index("scripts\\Start-WorkflowyNexusDaemon.ps1", readback)
    assert registration < restore < readback < public
    assert '8765,8766' in branch[readback:public]
    assert 'exit `$LASTEXITCODE' in branch[public:]


def synthetic_stdio_case(root):
    result = {'mode': 'stdio', 'caller_exit_code': 0, 'targets': [
        {'pid': 10, 'exit_code': 0, 'actual_handle_observation': True}]}
    (root / 'result.json').write_text(json.dumps(result))
    (root / 'target-10.ready.json').write_text(json.dumps({'transport': 'stdio',
        'server_imported': False, 'output_imported': False, 'console_oracles': {'no_console': True},
        'std_handles': {'stdout': {'file_type': 3}}}))
    (root / 'stdio-final-10.json').write_text(json.dumps({'entered': True,
        'http_owner_absent': True, 'console_oracles': {'no_console': True}}))
    output = b''.join(json.dumps({'jsonrpc': '2.0', 'id': number, 'result': {}}).encode() + b'\n'
                      for number in (1, 2, 3))
    (root / 'stdio.stdout.bin').write_bytes(output)
    (root / 'stdio.stderr.log').write_bytes(b'standalone diagnostic\n')
    (root / 'protocol-result.json').write_text(json.dumps({'protocol_target_pid': 10, 'transport': 'stdio',
        'shim_exit_code': 0, 'catalog_size': 2, 'messages': 3, 'stdout_bytes': len(output),
        'stdout_lfs': output.count(b'\n'), 'stdout_sha256': hashlib.sha256(output).hexdigest()}))
    (root / 'logs').mkdir()
    (root / 'logs/workflowy-mcp-server-10.log').write_text('legacy standalone file route remains valid\n')


def test_full_stdio_oracle_preserves_legacy_routes_but_has_no_http_owner(tmp_path):
    synthetic_stdio_case(tmp_path)
    row = verify_stdio_case(tmp_path)
    assert row['messages'] == 3 and row['legacy_file_routes_unchanged']


@pytest.mark.parametrize('fault', ['adopted', 'owner-present', 'wrong-exit', 'wrapper-pid', 'diagnostic-stdout', 'missing-reply'])
def test_full_stdio_oracle_rejects_protocol_and_exit_corruptions(tmp_path, fault):
    synthetic_stdio_case(tmp_path)
    if fault == 'adopted':
        (tmp_path / 'adopted-10.json').write_text('{}')
    elif fault == 'owner-present':
        path = tmp_path / 'stdio-final-10.json';value = json.loads(path.read_text())
        value['http_owner_absent'] = False;path.write_text(json.dumps(value))
    elif fault == 'wrong-exit':
        path = tmp_path / 'result.json';value = json.loads(path.read_text())
        value['targets'][0]['exit_code'] = 1;path.write_text(json.dumps(value))
    else:
        path = tmp_path / 'protocol-result.json';value = json.loads(path.read_text())
        if fault == 'wrapper-pid':
            value['protocol_target_pid'] = 20
        else:
            raw_path = tmp_path / 'stdio.stdout.bin';raw = raw_path.read_bytes()
            raw = b'diagnostic pollution\n' + raw if fault == 'diagnostic-stdout' else raw.replace(b'"id": 3', b'"id": 4')
            raw_path.write_bytes(raw)
            value.update(stdout_bytes=len(raw), stdout_lfs=raw.count(b'\n'), stdout_sha256=hashlib.sha256(raw).hexdigest())
        path.write_text(json.dumps(value))
    with pytest.raises((AssertionError, ValueError)):
        verify_stdio_case(tmp_path)


def synthetic_early_case(root, names=None):
    cases = [('help', 0, b'usage: workflowy-mcp', False),
        ('arguments', 2, b'error: unrecognized arguments: --u02-invalid-argument', False),
        ('daemon-import', 1, b'ImportError: U02-EARLY-FAULT-daemon-import', False),
        ('server-import', 1, b'ImportError: U02-EARLY-FAULT-server-import', True),
        ('guard-unavailable', 74, b'FATAL: cannot acquire the Workflowy writer guard at ', True),
        ('lifespan', 1, b'RuntimeError: U02-EARLY-FAULT-lifespan', True),
        ('run', 1, b'RuntimeError: U02-EARLY-FAULT-run', True),
        ('occupied-port', 3, b'error while attempting to bind on address', True)]
    names = names or ('help', 'arguments', 'daemon-import', 'server-import')
    cases = [row for row in cases if row[0] in names]
    targets, launches = [], []
    for pid, (name, code, diagnostic, adopted) in enumerate(cases, 10):
        targets.append({'pid': pid, 'early_case': name, 'exit_code': code,
            'actual_handle_observation': True, 'post_exit_file_released': True})
        launches.append({'case': name, 'pid': pid, 'actual_exit': code,
            'actual_process_handle': 100 + pid, 'logging_error': None})
        (root / f'target-{pid}.ready.json').write_text(json.dumps({'console_oracles': {'no_console': True},
            'server_imported': False, 'output_imported': False, 'read_lifetime_handles': [3], 'delete_file_error': 32,
            'channels': {'stdout': {'file_id_hex': 'file', 'granted_access': 4},
                         'stderr': {'file_id_hex': 'file', 'granted_access': 4}}}))
        (root / f'late-{pid}.json').write_text(json.dumps({'entered': True, 'console_oracles': {'no_console': True},
            'http_owner_present': adopted, 'managed_retired': adopted}))
        if adopted:
            (root / f'adopted-{pid}.json').write_text('{}')
        data = f'U02-EXIT-FIRST-OUT:{pid}\nU02-EXIT-FIRST-ERR:{pid}\nU02-EXIT-LATE:{pid}\n'.encode() + diagnostic + b'\n'
        if name in {'lifespan', 'run'}:
            # Every observed route is a whole traceback block; the fixture's
            # pinned multiplicity says how many complete routes exist.
            from windows_launch_exit_fixture import EARLY_TRACEBACK_ROUTES
            data = f'U02-EXIT-FIRST-OUT:{pid}\nU02-EXIT-FIRST-ERR:{pid}\nU02-EXIT-LATE:{pid}\n'.encode()
            data += f'U02-FAULT-ENTERED-{name}\n'.encode()
            block = (b'Traceback (most recent call last):\n'
                     b'  File "u02-early-fixture.py", line 7, in <module>\n'
                     b'    raise RuntimeError("injected")\n' + diagnostic + b'\n')
            data += block * EARLY_TRACEBACK_ROUTES[name]
        (root / f'canonical-{pid}.bin').write_bytes(data)
    (root / 'early-results.json').write_text(json.dumps(launches))
    (root / 'result.json').write_text(json.dumps({'mode': 'early', 'caller_exit_code': 0, 'targets': targets}))
    if 'occupied-port' in names:
        (root / 'occupied-port-condition.json').write_text(json.dumps({'holder_pid': 99,
            'address': ['127.0.0.1', 49152], 'exclusive': True, 'created_before_target': True}))


@pytest.mark.parametrize('fault', [None, 'wrong-code', 'missing-bind-error', 'not-exclusive', 'production-port'])
def test_occupied_port_oracle_requires_real_condition_and_actual_exit(tmp_path, fault):
    synthetic_early_case(tmp_path, ('occupied-port',))
    if fault == 'wrong-code':
        path = tmp_path / 'result.json';value = json.loads(path.read_text())
        value['targets'][0]['exit_code'] = 1;path.write_text(json.dumps(value))
    elif fault == 'missing-bind-error':
        path = tmp_path / 'canonical-10.bin'
        path.write_bytes(path.read_bytes().replace(b'error while attempting to bind on address', b''))
    elif fault:
        path = tmp_path / 'occupied-port-condition.json';value = json.loads(path.read_text())
        if fault == 'not-exclusive':
            value['exclusive'] = False
        else:
            value['address'][1] = 8766
        path.write_text(json.dumps(value))
    if fault:
        with pytest.raises(AssertionError):
            verify_early_case(tmp_path, ('occupied-port',))
    else:
        assert verify_early_case(tmp_path, ('occupied-port',))['cases'][0]['actual_exit'] == 3


def test_early_exit_oracle_closes_only_the_four_named_cases(tmp_path):
    synthetic_early_case(tmp_path)
    rows = verify_early_case(tmp_path)['cases']
    assert [row['actual_exit'] for row in rows] == [0, 2, 1, 1]


@pytest.mark.parametrize('fault', ['wrong-code', 'missing-diagnostic', 'duplicate-diagnostic',
    'pre-adopted', 'post-not-retired', 'lost-case', 'fake-handle', 'overwrite-right'])
def test_early_exit_oracle_rejects_independent_corruptions(tmp_path, fault):
    synthetic_early_case(tmp_path)
    if fault == 'wrong-code' or fault == 'lost-case':
        path = tmp_path / 'result.json';value = json.loads(path.read_text())
        if fault == 'wrong-code':
            value['targets'][0]['exit_code'] = 2
        else:
            value['targets'].pop()
        path.write_text(json.dumps(value))
    elif fault in {'missing-diagnostic', 'duplicate-diagnostic'}:
        path = tmp_path / 'canonical-12.bin';raw = path.read_bytes()
        marker = b'ImportError: U02-EARLY-FAULT-daemon-import'
        path.write_bytes(raw.replace(marker, b'' if fault == 'missing-diagnostic' else marker * 2))
    elif fault in {'pre-adopted', 'post-not-retired'}:
        path = tmp_path / ('late-10.json' if fault == 'pre-adopted' else 'late-13.json')
        value = json.loads(path.read_text())
        value['http_owner_present' if fault == 'pre-adopted' else 'managed_retired'] = fault == 'pre-adopted'
        path.write_text(json.dumps(value))
    elif fault == 'fake-handle':
        path = tmp_path / 'early-results.json';value = json.loads(path.read_text())
        value[0]['actual_process_handle'] = None;path.write_text(json.dumps(value))
    else:
        path = tmp_path / 'target-10.ready.json';value = json.loads(path.read_text())
        value['channels']['stdout']['granted_access'] |= 2;path.write_text(json.dumps(value))
    with pytest.raises(AssertionError):
        verify_early_case(tmp_path)


STARTUP_FAULTS = ('guard-unavailable', 'lifespan', 'run')


def test_startup_fault_oracle_distinguishes_real_path_and_injected_dependencies(tmp_path):
    synthetic_early_case(tmp_path, STARTUP_FAULTS)
    rows = verify_early_case(tmp_path, STARTUP_FAULTS)['cases']
    assert [row['actual_exit'] for row in rows] == [74, 1, 1]
    assert rows[0]['diagnostic_expected'] == 1
    assert all(row['diagnostic_expected'] is None and row['injected_dependency_entered_actual'] == 1 for row in rows[1:])


@pytest.mark.parametrize('fault', ['wrong-74', 'missing-diagnostic', 'owner-missing', 'duplicate-entry',
    'duplicate-block', 'missing-header', 'orphan-terminal', 'truncated-block'])
def test_startup_fault_oracle_rejects_corruptions(tmp_path, fault):
    synthetic_early_case(tmp_path, STARTUP_FAULTS)
    if fault == 'wrong-74':
        path = tmp_path / 'result.json';value = json.loads(path.read_text())
        value['targets'][0]['exit_code'] = 1;path.write_text(json.dumps(value))
    elif fault == 'missing-diagnostic':
        path = tmp_path / 'canonical-11.bin'
        path.write_bytes(path.read_bytes().replace(b'RuntimeError: U02-EARLY-FAULT-lifespan', b''))
    elif fault == 'owner-missing':
        path = tmp_path / 'late-10.json';value = json.loads(path.read_text())
        value['http_owner_present'] = False;path.write_text(json.dumps(value))
    elif fault == 'duplicate-block':
        path = tmp_path / 'canonical-11.bin';raw = path.read_bytes()
        marker = b'Traceback (most recent call last):\n'
        first = raw.index(marker)
        block = raw[first:raw.index(marker, first + len(marker))] if raw.count(marker) > 1 else raw[first:]
        path.write_bytes(raw + block)
    elif fault == 'missing-header':
        path = tmp_path / 'canonical-11.bin'
        path.write_bytes(path.read_bytes().replace(b'Traceback (most recent call last):\n', b'', 1))
    elif fault == 'orphan-terminal':
        path = tmp_path / 'canonical-12.bin'
        path.write_bytes(path.read_bytes() + b'RuntimeError: U02-EARLY-FAULT-run\n')
    elif fault == 'truncated-block':
        path = tmp_path / 'canonical-12.bin'
        path.write_bytes(path.read_bytes().replace(b'  File "u02-early-fixture.py", line 7, in <module>\n', b'', 1))
    else:
        path = tmp_path / 'canonical-12.bin';raw = path.read_bytes()
        marker = b'U02-FAULT-ENTERED-run\n';path.write_bytes(raw.replace(marker, marker * 2))
    with pytest.raises(AssertionError):
        verify_early_case(tmp_path, STARTUP_FAULTS)


def test_early_driver_isolates_the_authoritative_test_runtime_per_case(monkeypatch, tmp_path):
    """Model only: detect real test-runtime precedence, not a native guard pass."""
    from types import SimpleNamespace
    import windows_launch_exit_fixture as fixture
    from workflowy_mcp import daemon_launch, carto_job_governance as gov, config
    from workflowy_mcp.coherence import paths
    monkeypatch.setenv('D2_EXIT_CASE_ROOT', str(tmp_path))
    monkeypatch.setenv('D2_EXIT_SELECTION', ','.join(STARTUP_FAULTS))
    monkeypatch.setenv('WORKFLOWY_MCP_TEST_RUNTIME_DIR', str(tmp_path / 'original-runtime'))
    monkeypatch.setenv('CARTOGRAPHER_JOBS_DIR', str(tmp_path / 'original-jobs'))
    api = SimpleNamespace(base_url='https://127.0.0.1:9', api_key=SimpleNamespace(get_secret_value=lambda: 'fake'))
    monkeypatch.setattr(config, 'get_server_config', lambda **kw: SimpleNamespace(get_api_config=lambda: api))
    monkeypatch.setattr(gov, 'derive_account_scope_id', lambda *args: 'a' * 32)
    monkeypatch.setattr(paths, 'writer_lock_path', lambda scope: Path(os.environ['WORKFLOWY_MCP_TEST_RUNTIME_DIR']) / scope / 'writer.lock')
    observed = []

    class Child:
        logging_error = None
        _process = 123
        def __init__(self, case):
            self.pid = 100 + len(observed)
            self.log_path = str(tmp_path / (case + '.log'))
            self.case = case
        def poll(self):
            return 74 if self.case == 'guard-unavailable' else 1
        def close(self):
            pass

    def launch(base, venv, argv, *, env):
        name = env['D2_EARLY_CASE']
        expected = tmp_path / ('runtime-' + name)
        assert env['WORKFLOWY_MCP_TEST_RUNTIME_DIR'] == str(expected)
        if name == 'guard-unavailable':
            assert (expected / ('a' * 32) / 'writer.lock').is_dir()
        else:
            assert not (expected / ('a' * 32) / 'writer.lock').exists()
        observed.append(dict(env))
        return Child(name)

    monkeypatch.setattr(daemon_launch, 'launch_daemon', launch)
    fixture.early_driver()
    assert len(observed) == 3 and len({row['WORKFLOWY_MCP_TEST_RUNTIME_DIR'] for row in observed}) == 3
    assert os.environ['WORKFLOWY_MCP_TEST_RUNTIME_DIR'] == str(tmp_path / 'original-runtime')
    assert os.environ['CARTOGRAPHER_JOBS_DIR'] == str(tmp_path / 'original-jobs')


# @beacon[
#   id=windows-launch-exit@native-busy-proof,
#   role=test_windows_actual_start_and_shim_busy_exit: actual own-process exit and protocol proof,
#   slice_labels=nexus-loading-flow,mci-harness,
#   kind=ast,
#   comment=Separately runs unchanged public Start or actual native stdio shim under shared containment; real OS guard contention yields interpreter exit 75 while an unrelated descendant stays alive and the shim retries then serves real protocol calls before ordinary daemon drain and natural exit.,
# ]
@pytest.mark.parametrize("mode", ["start", "shim"])
def test_windows_actual_start_and_shim_busy_exit(mode):
    from windows_fixture import run_controller, scratch_root, windows_path
    native = os.environ.get("NEXUS_RESTART_NATIVE_PYTHON")
    source = os.environ.get("NEXUS_RESTART_SOURCE_ROOT")
    if not (native and source and shutil.which("pwsh.exe")):
        pytest.skip("explicit native Windows dependency/source inputs unavailable")
    scratch = scratch_root("NEXUS_RESTART_TEST_SCRATCH") / ("exit-" + mode + "-" + uuid4().hex)
    run_controller(Path(__file__).with_name("windows_launch_exit_contract.ps1"), scratch,
        ["-SourceRoot", source, "-NativePython", native, "-Scratch", windows_path(scratch), "-Mode", mode], budget=300)
    out = (scratch / "controller.stdout.log").read_text(encoding="utf-8-sig", errors="replace")
    err = (scratch / "controller.stderr.log").read_text(encoding="utf-8-sig", errors="replace")
    assert (scratch / "exit-code.txt").read_text().strip() == "0", out + err + str(scratch)
    if mode == 'start':
        expected = json.loads((scratch / 'start-expected-environment.json').read_text(encoding='utf-8-sig'))
        observed = json.loads((scratch / 'start-invocation-environment.json').read_text(encoding='utf-8-sig'))
        assert expected == observed
        assert int(observed['WORKFLOWY_MCP_HTTP_PORT']) not in (0, 8765, 8766)
    else:
        source_pin = json.loads((scratch / 'source-manifest.json').read_text())
        protocol = json.loads((scratch / 'protocol-result.json').read_text())
        peer = protocol['initialized']['result']['_meta']['workflowy-nexus/daemon']
        assert peer['commit'] == source_pin['commit'] and peer['commit_time'] == source_pin['commit_time']
    oracle = verify_exit_case(scratch)
    (scratch / "independent-file-oracle.json").write_text(json.dumps(oracle, indent=2))
    print(f"Actual {mode} busy-exit/protocol evidence: {scratch}")


# @beacon[
#   id=windows-launch-exit@native-full-stdio,
#   role=test_windows_full_stdio_protocol_isolation: actual explicit stdio branch,
#   slice_labels=nexus-loading-flow,mci-harness,
#   kind=ast,
#   comment=Drives real initialize catalog and ping through explicit full stdio in an owned detached base interpreter; retains exact stdout and stderr bytes original pipe slots no HTTP adoption and actual normal interpreter exit on EOF while keeping legacy standalone file behavior unchanged.,
# ]
def test_windows_full_stdio_protocol_isolation():
    from windows_fixture import run_controller, scratch_root, windows_path
    native = os.environ.get('NEXUS_RESTART_NATIVE_PYTHON')
    source = os.environ.get('NEXUS_RESTART_SOURCE_ROOT')
    if not (native and source and shutil.which('pwsh.exe')):
        pytest.skip('explicit native Windows dependency/source inputs unavailable')
    scratch = scratch_root('NEXUS_RESTART_TEST_SCRATCH') / ('full-stdio-' + uuid4().hex)
    run_controller(Path(__file__).with_name('windows_launch_exit_contract.ps1'), scratch,
        ['-SourceRoot', source, '-NativePython', native, '-Scratch', windows_path(scratch), '-Mode', 'stdio'], budget=300)
    out = (scratch / 'controller.stdout.log').read_text(encoding='utf-8-sig', errors='replace')
    err = (scratch / 'controller.stderr.log').read_text(encoding='utf-8-sig', errors='replace')
    assert (scratch / 'exit-code.txt').read_text().strip() == '0', out + err + str(scratch)
    oracle = verify_stdio_case(scratch)
    (scratch / 'independent-stdio-oracle.json').write_text(json.dumps(oracle, indent=2))
    print(f'Actual full-stdio protocol evidence: {scratch}')


# @beacon[
#   id=windows-launch-exit@native-early-exits,
#   role=test_windows_native_early_entry_exits: actual pre-run exit rows,
#   slice_labels=nexus-loading-flow,mci-harness,
#   kind=ast,
#   comment=Runs the real binding and package entry through native help bad arguments and injected pre/post-adoption import failures; retains actual interpreter handles exit codes canonical bytes two console oracles entered late callbacks and post-exit file release without changing protected source or normal product flags.,
# ]
def test_windows_native_early_entry_exits():
    from windows_fixture import run_controller, scratch_root, windows_path
    native = os.environ.get('NEXUS_RESTART_NATIVE_PYTHON')
    source = os.environ.get('NEXUS_RESTART_SOURCE_ROOT')
    if not (native and source and shutil.which('pwsh.exe')):
        pytest.skip('explicit native Windows dependency/source inputs unavailable')
    scratch = scratch_root('NEXUS_RESTART_TEST_SCRATCH') / ('early-entry-' + uuid4().hex)
    run_controller(Path(__file__).with_name('windows_launch_exit_contract.ps1'), scratch,
        ['-SourceRoot', source, '-NativePython', native, '-Scratch', windows_path(scratch), '-Mode', 'early'], budget=300)
    out = (scratch / 'controller.stdout.log').read_text(encoding='utf-8-sig', errors='replace')
    err = (scratch / 'controller.stderr.log').read_text(encoding='utf-8-sig', errors='replace')
    assert (scratch / 'exit-code.txt').read_text().strip() == '0', out + err + str(scratch)
    oracle = verify_early_case(scratch)
    (scratch / 'independent-early-oracle.json').write_text(json.dumps(oracle, indent=2))
    print(f'Actual early-entry exit evidence: {scratch}')


# @beacon[
#   id=windows-launch-exit@native-startup-faults,
#   role=test_windows_native_startup_fault_exits: actual startup and run failure exits,
#   slice_labels=nexus-loading-flow,mci-harness,
#   kind=ast,
#   comment=Runs only the three new affected cells: a real isolated unavailable guard path and injected permitted setup_logging/async-run dependencies; witnesses actual codes canonical diagnostics entered finalization and file release without editing the protected lifespan guard or core bodies.,
# ]
def test_windows_native_startup_fault_exits():
    from windows_fixture import run_controller, scratch_root, windows_path
    native = os.environ.get('NEXUS_RESTART_NATIVE_PYTHON')
    source = os.environ.get('NEXUS_RESTART_SOURCE_ROOT')
    if not (native and source and shutil.which('pwsh.exe')):
        pytest.skip('explicit native Windows dependency/source inputs unavailable')
    scratch = scratch_root('NEXUS_RESTART_TEST_SCRATCH') / ('startup-faults-' + uuid4().hex)
    run_controller(Path(__file__).with_name('windows_launch_exit_contract.ps1'), scratch,
        ['-SourceRoot', source, '-NativePython', native, '-Scratch', windows_path(scratch), '-Mode', 'early',
         '-EarlyCases', ','.join(STARTUP_FAULTS)], budget=300)
    out = (scratch / 'controller.stdout.log').read_text(encoding='utf-8-sig', errors='replace')
    err = (scratch / 'controller.stderr.log').read_text(encoding='utf-8-sig', errors='replace')
    assert (scratch / 'exit-code.txt').read_text().strip() == '0', out + err + str(scratch)
    oracle = verify_early_case(scratch, STARTUP_FAULTS)
    (scratch / 'independent-early-oracle.json').write_text(json.dumps(oracle, indent=2))
    print(f'Actual startup/run fault exit evidence: {scratch}')


# @beacon[
#   id=windows-launch-exit@native-occupied-port,
#   role=test_windows_native_occupied_port_exit: actual occupied-port failure,
#   slice_labels=nexus-loading-flow,mci-harness,
#   kind=ast,
#   comment=Holds a real private exclusive Winsock listener while the actual detached package entry runs; requires actual interpreter exit 3 retained bind diagnostics late retirement both console oracles and file release with no injected bind error or protected source change.,
# ]
def test_windows_native_occupied_port_exit():
    from windows_fixture import run_controller, scratch_root, windows_path
    native = os.environ.get('NEXUS_RESTART_NATIVE_PYTHON')
    source = os.environ.get('NEXUS_RESTART_SOURCE_ROOT')
    if not (native and source and shutil.which('pwsh.exe')):
        pytest.skip('explicit native Windows dependency/source inputs unavailable')
    scratch = scratch_root('NEXUS_RESTART_TEST_SCRATCH') / ('occupied-port-' + uuid4().hex)
    run_controller(Path(__file__).with_name('windows_launch_exit_contract.ps1'), scratch,
        ['-SourceRoot', source, '-NativePython', native, '-Scratch', windows_path(scratch), '-Mode', 'early',
         '-EarlyCases', 'occupied-port'], budget=300)
    out = (scratch / 'controller.stdout.log').read_text(encoding='utf-8-sig', errors='replace')
    err = (scratch / 'controller.stderr.log').read_text(encoding='utf-8-sig', errors='replace')
    assert (scratch / 'exit-code.txt').read_text().strip() == '0', out + err + str(scratch)
    oracle = verify_early_case(scratch, ('occupied-port',))
    (scratch / 'independent-early-oracle.json').write_text(json.dumps(oracle, indent=2))
    print(f'Actual occupied-port exit evidence: {scratch}')
