"""Shared native/WSL lane: real adapter traffic, reset witnesses and OS exit.

The timing/native cell runs alone with --serial and explicitly supplied native
source, interpreter and saved snapshot. A skip is never native acceptance.
"""
from __future__ import annotations

import asyncio
import io
import json
import os
from pathlib import Path
import shutil
import select
import signal
import subprocess
import sys
import time
import types
from uuid import uuid4

import pytest

import windows_wsl_clients as clients
import windows_fixture_cache as cache_fixture
from windows_fixture import run_controller, scratch_root, windows_path


def test_wsl_environment_cannot_fall_through_to_live_credentials(monkeypatch, tmp_path):
    monkeypatch.setenv("WORKFLOWY_BROKER_TOKEN_FILE", "/real/token")
    monkeypatch.setenv("WORKFLOWY_NEXUS_CONFIG", "/real/config")
    monkeypatch.setenv("HTTPS_PROXY", "http://real-proxy")
    monkeypatch.setenv("OPENCODE_BASE", "http://127.0.0.1:4096")
    env = clients.private_environment("http://192.0.2.1:19876/mcp", tmp_path / "private")
    assert "WORKFLOWY_BROKER_TOKEN_FILE" not in env and "WORKFLOWY_NEXUS_CONFIG" not in env
    assert "HTTPS_PROXY" not in env
    assert env["WORKFLOWY_MCP_URL"] == "http://192.0.2.1:19876/mcp"
    assert env["WORKFLOWY_BROKER_TOKEN"] == clients.TOKEN
    assert env["HOME"] == str(tmp_path / "private")
    assert env["OPENCODE_BASE"] == "http://127.0.0.1:9"
    settings = json.loads(Path(env["OC_SESSION_HISTORY_CONFIG"]).read_text())
    assert settings["library_dir"].startswith(str(tmp_path))
    with pytest.raises(ValueError):
        clients.private_environment("http://192.0.2.1:8766/mcp", tmp_path / "wrong")


def test_saved_fixture_preserves_source_nodes_and_has_live_parented_archives(tmp_path):
    original = {"snapshot_timestamp": "2026-11-03T00:00:00Z", "nodes_export": {"nodes": [
        {"id": "fixture-original", "name": "[ap:U01000] original fixture", "note": "unchanged"}]}}
    path = tmp_path / "saved.json"
    path.write_text(json.dumps(original))
    before = path.read_bytes()
    payload, live, archives, descriptor, timestamp = cache_fixture.fixture_payload(path, with_metadata=True)
    assert payload["nodes"][0] == original["nodes_export"]["nodes"][0]
    assert path.read_bytes() == before and timestamp == original["snapshot_timestamp"]
    assert len(live) == 222 and len(archives) == 20 and len(descriptor["programs"]) == 240
    assert "U01000" not in {row["core"] for row in descriptor["programs"]}
    assert all(len(row["core"]) == 6 for row in descriptor["programs"])
    assert all(records[0]["parent_id"] == descriptor["container"] for records in archives)


def test_restart_receipt_gap_uses_native_monotonic_not_cross_os_wall_clocks():
    assert clients.receipt_gap_bounds(1000, 1040.25, 0.125) == [40.25, 40.375]
    with pytest.raises(AssertionError, match="QPC"):
        clients.receipt_gap_bounds(1040, 1000, 0.1)


def test_cold_call_cannot_bind_the_catalog_client_to_an_old_endpoint(monkeypatch, tmp_path):
    calls = []
    class Peer:
        def __init__(self, *args):
            calls.append("private peer before SDK import")
        def close(self):
            calls.append("private peer collected")
    async def cold(*args, **kwargs):
        calls.append("cold SDK call")
        raise RuntimeError("controlled cold failure")
    monkeypatch.setattr(clients, 'client_manifest', lambda _root: {'sha256': {}})
    monkeypatch.setattr(clients, 'IsolatedOpenCode', Peer)
    monkeypatch.setattr(clients, 'client_read', cold)
    monkeypatch.setitem(sys.modules, 'oc_common', types.SimpleNamespace(WorkflowyHTTP=object))
    (tmp_path / 'wsl-old.json').write_text(json.dumps({'identity': {'instance_id': 'old'}}))
    (tmp_path / 'cold-launch-start.json').write_text('{}')
    with pytest.raises(RuntimeError, match='controlled cold failure'):
        asyncio.run(clients.run_scenario('python', tmp_path, 'http://192.0.2.1:19876/mcp', tmp_path, 'never executed'))
    assert calls == ['private peer before SDK import', 'cold SDK call', 'private peer collected']


def test_isolated_opencode_constructor_cannot_target_the_live_service(monkeypatch, tmp_path):
    seen = {}
    binary = tmp_path / "opencode-fixture"
    binary.write_bytes(b"fixture, never executed")
    monkeypatch.setenv("OPENCODE_BASE", "http://127.0.0.1:4096")
    monkeypatch.setenv("OPENCODE_PASSWORD", "never-inherit-this")
    monkeypatch.setitem(sys.modules, "oc_client", types.SimpleNamespace())

    def spawn(argv, **kwargs):
        seen.update(argv=argv, **kwargs)
        return types.SimpleNamespace(pid=123)

    monkeypatch.setattr(clients.subprocess, "Popen", spawn)
    monkeypatch.setattr(clients, "pid_identity", lambda pid: {"pid": pid, "start_ticks": 1, "pgid": 1, "executable": str(binary)})
    peer = clients.IsolatedOpenCode(str(binary), tmp_path, "http://192.0.2.1:19876/mcp", tmp_path)
    peer.log.close()  # The fake PID is never sent to real cleanup.
    assert seen["env"]["OPENCODE_BASE"] != "http://127.0.0.1:4096"
    assert seen["env"]["OPENCODE_PASSWORD"] == "u01-isolated-never-live"
    config = json.loads((Path(seen["env"]["XDG_CONFIG_HOME"]) / "opencode/opencode.json").read_text())
    assert config["plugins"] == []
    assert config["mcp"]["servers"]["workflowy"]["url"] == "http://192.0.2.1:19876/mcp"


def test_wsl_cleanup_does_not_signal_a_reused_pid(monkeypatch):
    calls = []

    class Process:
        pid = 123
        def poll(self):
            return None
        def send_signal(self, value):
            calls.append(value)

    child = object.__new__(clients.OwnedClient)
    child.process = Process()
    child.identity = {"pid": 123, "start_ticks": 1, "executable": "/old/python"}
    child.stdout, child.stderr = io.StringIO(), io.StringIO()
    monkeypatch.setattr(clients, "pid_identity", lambda pid: {"pid": pid, "start_ticks": 2, "executable": "/other/python"})
    with pytest.raises(AssertionError, match="creation identity changed"):
        child.close()
    assert calls == []


@pytest.mark.skipif(os.name == "nt", reason="Linux pidfd/process-group closure")
def test_wsl_failed_observer_cleans_before_ledger_child(tmp_path):
    code = (
        "import os,time; p=os.fork(); "
        "open('child-pid','w').write(str(p)) if p else None; time.sleep(300)"
    )
    with (tmp_path / "stdout.log").open("w") as out:
        owner = subprocess.Popen([sys.executable, "-c", code], cwd=tmp_path, start_new_session=True,
                                 stdout=out, stderr=out)
    identity = clients.pid_identity(owner.pid)
    fd = os.pidfd_open(owner.pid)
    child_identity = None
    try:
        deadline = time.monotonic() + 5
        while not (tmp_path / "child-pid").exists():
            assert time.monotonic() < deadline
            time.sleep(0.01)
        child = int((tmp_path / "child-pid").read_text())
        child_identity = clients.pid_identity(child)
        clients.signal_owned(identity, signal.SIGTERM)
        assert select.select([fd], [], [], 5)[0]
        rows = clients.cleanup_client_group(identity, tmp_path)
        assert any(row["pid"] == child and row["forced_test_cleanup"] for row in rows)
    finally:
        if not clients.process_exited(fd):
            clients.signal_owned(identity, signal.SIGKILL)
            select.select([fd], [], [], 5)
        try:
            clients.cleanup_client_group(identity, tmp_path)
        finally:
            # Independent rescue of the fault-injection apparatus, even if the
            # owner algorithm under test itself raises. Never hides a red cell.
            if child_identity:
                clients.signal_owned(child_identity, signal.SIGKILL)
            owner.wait(timeout=5)
            os.close(fd)


# @beacon[
#   id=daemon-fixes@test-real-wsl,
#   role=test_windows_daemon_fixes_real_wsl: shared realistic Windows/WSL foundation,
#   slice_labels=nexus-loading-flow,nexus--daemon,mci-harness,
#   kind=ast,
#   comment=Reuses contained Start CIM Restart and full-size WSL traffic; the retained-session cell holds dozens of real GET streams and an accepted POST wire tail through actual old-process exit beside the unchanged reset cell and existing semantic and observer qualifications.,
# ]
@pytest.mark.timing
def test_windows_daemon_fixes_real_wsl():
    """Exercise real WSL traffic, selected retained sessions, semantic jobs and observers."""
    native = os.environ.get("NEXUS_RESTART_NATIVE_PYTHON")
    source = os.environ.get("NEXUS_RESTART_SOURCE_ROOT")
    snapshot = os.environ.get("NEXUS_DAEMON_FIXES_SNAPSHOT")
    if not (native and source and snapshot and os.name != "nt" and shutil.which("pwsh.exe")):
        pytest.skip("real WSL lane requires explicit native/source/saved-cache inputs")
    companion = Path(os.environ.get("NEXUS_WSL_COMPANION_ROOT", "/mnt/e/__daniel347x/__Dan_Root/__repos/opencode-companion"))
    python = os.environ.get("NEXUS_WSL_CLIENT_PYTHON", "/mnt/e/__daniel347x/__Dan_Root/__repos/workflowy-nexus-mcp-tools/.venv-wsl/bin/python")
    opencode_binary = os.environ.get("NEXUS_WSL_OPENCODE_BINARY", str(Path.home() / ".opencode/bin/opencode"))
    gateway = subprocess.check_output(["ip", "route", "show", "default"], text=True, timeout=10).split()[2]
    scratch = scratch_root("NEXUS_RESTART_TEST_SCRATCH") / ("wsl-" + uuid4().hex)
    observer = None
    observer_identity = None
    observer_fd = None
    streams = []

    def tick(path):
        nonlocal observer, observer_identity, observer_fd
        ready = path / "wsl-old.json"
        if observer is None and ready.exists():
            # File publication is a small native IPC witness, not readiness by
            # dark port; the real client verifies identity immediately itself.
            try:
                row = json.loads(ready.read_text(encoding="utf-8-sig"))
            except (ValueError, OSError):
                return
            streams.extend(((path / "wsl-observer.stdout.log").open("w"), (path / "wsl-observer.stderr.log").open("w")))
            observer = subprocess.Popen(
                [python, str(Path(clients.__file__).resolve()), "--scenario", "--python", python,
                 "--opencode-binary", opencode_binary,
                 "--companion", str(companion), "--url", row["url"], "--scratch", str(path),
                 "--output", str(path / "wsl-result.json")],
                env=clients.private_environment(row["url"], path / "observer-home"),
                stdin=subprocess.DEVNULL, stdout=streams[0], stderr=streams[1], start_new_session=True,
            )
            observer_fd = os.pidfd_open(observer.pid)
            observer_identity = clients.pid_identity(observer.pid)
            clients.write_json(path / "wsl-observer-owner.json", observer_identity)
        if observer is not None and clients.process_exited(observer_fd) and not (path / "wsl-result.json").exists():
            if (os.environ.get("D2_OUTPUT_QUALIFICATION") or os.environ.get('D2_SEMANTIC_QUALIFICATION')
                    or os.environ.get("D2_IDLE_STREAMS_QUALIFICATION")):
                # Preserve canonical files and let the existing coordinator
                # drain owned work before reporting the observer's red. A
                # failed-observer release is not a passed workload.
                for name in ("wsl-start-restart", "release-job", "observer-release-original", "observer-release-jobs", "wsl-same-checked", "wsl-complete", "idle-release-body"):
                    (path / name).write_text("failed observer: ordinary owned cleanup")
                if os.environ.get('D2_SEMANTIC_QUALIFICATION'):
                    (path / 'semantic-release-finalizer').write_text('failed observer: ordinary owned finalizer cleanup')
                if os.environ.get('D2_WHOLE_WORK_QUALIFICATION'):
                    for stage in ('body', 'persistence', 'refresh'):
                        (path / ('whole-release-' + stage)).write_text('failed observer: ordinary whole-work cleanup')
                    for case in ('lost', 'adopt', 'failed', 'folder', 'probe', 'markdown', 'bulk', 'folder-failed', 'md-failed'):
                        for stage in ('body', 'persistence'):
                            (path / ('whole-release-' + stage + '-' + case)).write_text('failed observer: ordinary semantic-job cleanup')
                        (path / ('whole-window-' + case)).unlink(missing_ok=True)
            else:
                raise AssertionError(f"real WSL observer failed: {path}")

    try:
        arguments = ["-SourceRoot", source, "-NativePython", native, "-Scratch", windows_path(scratch),
                     "-WslAddress", gateway, "-CacheSnapshot", windows_path(Path(snapshot)), "-ProductionLaunch"]
        if os.environ.get("NEXUS_QUALIFICATION_WHEEL"):
            arguments += ["-InstalledWheel", windows_path(Path(os.environ["NEXUS_QUALIFICATION_WHEEL"])),
                           "-InstalledCommit", os.environ["NEXUS_QUALIFICATION_COMMIT"]]
        if os.environ.get('NEXUS_QUALIFICATION_PRIOR_WHEEL'):
            arguments += ['-InstalledPriorWheel', windows_path(Path(os.environ['NEXUS_QUALIFICATION_PRIOR_WHEEL'])),
                          '-InstalledPriorCommit', os.environ['NEXUS_QUALIFICATION_PRIOR_COMMIT']]
        if os.environ.get("D2_OUTPUT_CENSUS"):
            arguments.append("-OutputCensus")
        if os.environ.get("D2_OUTPUT_QUALIFICATION"):
            arguments.append("-OutputQualification")
        if os.environ.get('D2_SEMANTIC_QUALIFICATION'):
            arguments.append('-SemanticQualification')
        if os.environ.get('D2_WHOLE_WORK_QUALIFICATION'):
            arguments.append('-WholeWorkQualification')
        if os.environ.get('D2_SEMANTIC_JOB_QUALIFICATION'):
            arguments.append('-SemanticJobQualification')
        if os.environ.get('D2_DIAGNOSTIC_QUALIFICATION'):
            arguments.append('-DiagnosticQualification')
        if os.environ.get('D2_OBSERVER_QUALIFICATION'):
            arguments.append('-ObserverQualification')
        if os.environ.get('D2_STARTUP_QUALIFICATION'):
            arguments += ['-StartupQualification', os.environ['D2_STARTUP_QUALIFICATION']]
        if os.environ.get('D2_BROKER_QUALIFICATION'):
            arguments.append('-BrokerQualification')
        if os.environ.get("D2_IDLE_STREAMS_QUALIFICATION"):
            arguments.append("-IdleStreamsQualification")
        prepare = None
        if os.environ.get('NEXUS_QUALIFICATION_INSTALL_CACHE_SEED'):
            from windows_fixture import copy_installer_cache
            seed = Path(os.environ['NEXUS_QUALIFICATION_INSTALL_CACHE_SEED']).resolve()
            assert seed.is_relative_to(Path('/mnt/c/tmp/daemon-fixes/C086-integrated-qualification'))
            def prepare(path):
                copy_installer_cache(seed, path / 'deployments/install-cache', path / 'install-cache-copy.json')
            arguments.append('-OfflineInstaller')
        run_controller(Path(__file__).with_name("windows_restart_real.ps1"), scratch,
                       arguments,
                         budget=1200, on_tick=tick, prepare=prepare)
        assert observer is not None, f"native fixture never exposed its WSL peer: {scratch}"
        assert select.select([observer_fd], [], [], 30)[0], f"WSL observer did not finish: {scratch}"
        assert (scratch / "exit-code.txt").read_text().strip() == "0", f"native restart failed: {scratch}"
        assert (scratch / "wsl-result.json").exists(), f"real WSL observer failed; canonical files preserved: {scratch}"
        result = json.loads((scratch / "wsl-result.json").read_text())
        native_result = json.loads((scratch / "result.json").read_text(encoding="utf-8-sig"))
        assert native_result["old_exited"] and native_result["old_launchers_exited"]
        assert native_result["accepted_work_completed"] and native_result["same_version_exited"]
        assert native_result["production_launch"] and not native_result["substituted_start_step"]
        assert native_result["framework_versions"]["frameworks"]["uvicorn"] == "0.54.0"
        assert native_result["old_exit_code"] == native_result["same_version_exit_code"] == 0
        assert result["cold"]["first_wsl_tool_call"]["value"]["pid"] == native_result["old"]["pid"]
        assert result["cold"]["launch_to_first_wsl_call_s_bounds"][0] > 0
        if os.environ.get('NEXUS_QUALIFICATION_PRIOR_WHEEL'):
            from windows_installed_qualification import verify_release_pair
            pair = {'native': native_result,
                    'selection': json.loads((scratch / 'installed-release-pair.json').read_text(encoding='utf-8-sig')),
                    'installed': [json.loads((scratch / name).read_text()) for name in ('installed-inventory-prior.json', 'installed-inventory.json')],
                    'manifests': [json.loads(Path(os.environ[key] + '.manifest.json').read_text()) for key in ('NEXUS_QUALIFICATION_PRIOR_WHEEL', 'NEXUS_QUALIFICATION_WHEEL')]}
            verify_release_pair(pair)
            (scratch / 'independent-release-pair.json').write_text(json.dumps(pair, indent=2))
        exits = [json.loads(line) for line in (scratch / "actual-interpreter-exits.jsonl").read_text().splitlines()]
        assert len(exits) == 3 and all(row["exited"] and row["exit_code"] == 0
            and row["post_exit_delete_sharing_released"] and row["creation_filetime"] for row in exits)
        assert len(result["batches"]) == 3 and all(batch["fresh_processes"] == 32 for batch in result["batches"])
        assert all(sample["pending_dead_transports"] == 0 for sample in result["samples"])
        assert "natural_reset_reproduced" in result  # A natural-reset gap is reported, never invented.
        assert result["deliberate_reset_witness"]["counts"]["long_sse_actual_detach"] == 1
        assert len(result["opencode_catalogs"]) == 3 and len(result["seal_commands"]) == 3
        if os.environ.get("D2_IDLE_STREAMS_QUALIFICATION"):
            clients.verify_idle_stream_cell(scratch, native_result, result["idle_streams"])
        if os.environ.get('D2_OBSERVER_QUALIFICATION'):
            sys.path.insert(0, str(companion / 'scripts'))
            from test_observer_budget_real import verify_native_observers
            verify_native_observers(result['observer_qualification'])
        if os.environ.get('D2_SEMANTIC_QUALIFICATION'):
            from windows_semantic_qualification import verify
            oracle = verify(scratch)
            (scratch / 'independent-semantic-oracle.json').write_text(json.dumps(oracle, ensure_ascii=False, indent=2))
        if os.environ.get('D2_WHOLE_WORK_QUALIFICATION'):
            from windows_whole_work import collect
            collect(scratch)
        if os.environ.get('D2_STARTUP_QUALIFICATION'):
            from windows_startup_qualification import collect
            collect(scratch)
        if os.environ.get('D2_BROKER_QUALIFICATION'):
            from windows_broker_qualification import collect
            collect(scratch)
        if os.environ.get('D2_DIAGNOSTIC_QUALIFICATION'):
            from windows_semantic_qualification import verify_diagnostic_matrix, verify_reconcile_diagnostics
            diagnostic = result['diagnostic_matrix']['d1']
            verify_diagnostic_matrix(diagnostic)
            verify_reconcile_diagnostics(result['diagnostic_matrix']['u07'])
            data = (scratch / 'logs' / f'workflowy-mcp-server-{diagnostic["pid"]}.log').read_bytes()
            assert data.count(b'WARNING: export_nodes_impl: node ') == diagnostic['counts']['emitted']
            for row in diagnostic['rows']:
                marker = f'node {row["handle"]} not present in cached /nodes-export'.encode()
                expected = int(row['case'] in ('returned-error', 'raised-error', 'unknown-outcome', 'vanished', 'unresolved', 'unscoped'))
                assert data.count(marker) == expected, (row['label'], data.count(marker), expected)
            assert data.count(b'node C114 inherited missing node not present') == 1
            assert data.count(b'C114 unknown reconcile diagnostic') == 1
            assert data.count(b'C114 original update callback failure') == 1
            (scratch / 'independent-diagnostic-file.json').write_text(json.dumps({
                'bytes': len(data), 'physical_lfs': data.count(b'\n'),
                'sha256': __import__('hashlib').sha256(data).hexdigest(),
                'warning_occurrences': diagnostic['counts']['emitted'],
                'scope': 'Actual post-exit canonical file, separate from logical decisions'}, indent=2))
        if os.environ.get("D2_OUTPUT_QUALIFICATION"):
            from windows_output_qualification import verify_file
            pid = native_result["old"]["pid"]
            verify_file(scratch, pid)
            boundary = json.loads((scratch / f"output-boundary-{pid}.json").read_text())
            assert not boundary["server_imported_at_capture"] and not boundary["capture_errors"]
            assert set(boundary["retained_streams"].values()) == {"FileIO"}
            assert boundary["retired_attributes_absent"] and boundary["console_oracles"]["no_console"]
            assert result["after_faulthandler"]["value"]["daemon"]["instance_id"] == native_result["old"]["instance_id"]
            assert len(result["counter_samples"]) == 6
            assert len({row["value"]["instance_id"] for row in result["counter_samples"]}) == 3
        # Same checkpoints after equal loads; no magic total handle count.
        stable = [sample["handles"] for sample in result["samples"][1:]]
        assert max(stable) - min(stable) <= 4, "quiescent handle growth exceeds the two control-connection pairs"
        print(f"Real WSL/native evidence: {scratch}")
    finally:
        if observer is not None:
            forced = False
            if not clients.process_exited(observer_fd):
                clients.signal_owned(observer_identity, signal.SIGTERM)
                forced = True
                if not select.select([observer_fd], [], [], 10)[0]:
                    clients.signal_owned(observer_identity, signal.SIGKILL)
                    assert select.select([observer_fd], [], [], 5)[0], "owned observer exit unobserved"
            children = clients.cleanup_client_group(observer_identity, scratch)
            observer.wait(timeout=5)
            os.close(observer_fd)
            clients.write_json(scratch / "wsl-observer-cleanup.json", {**observer_identity,
                "exit": observer.returncode, "forced_test_cleanup": forced, "child_cleanup": children, "observed": time.time()})
        for stream in streams:
            stream.close()


def test_owned_installer_cache_copy_materializes_only_contained_artifacts(tmp_path):
    from windows_fixture import copy_installer_cache
    source = tmp_path / 'install-cache'
    (source / 'archive-v0/data').mkdir(parents=True)
    (source / 'archive-v0/data/file').write_bytes(b'owned public package artifact\n')
    (source / 'wheels-v6').mkdir()
    (source / 'wheels-v6/link').symlink_to(source / 'archive-v0/data', target_is_directory=True)
    destination = tmp_path / 'copied'
    record = copy_installer_cache(source, destination, tmp_path / 'copy.json')
    assert not (destination / 'wheels-v6/link').is_symlink()
    assert (destination / 'wheels-v6/link/file').read_bytes() == b'owned public package artifact\n'
    assert len(record['files']) == 2 and not record['installed_site_borrowed']
    (source / 'wheels-v6/outside').symlink_to(tmp_path / 'not-an-artifact')
    with pytest.raises(AssertionError, match='leaves owned artifact'):
        copy_installer_cache(source, tmp_path / 'rejected', tmp_path / 'rejected.json')


def test_diagnostic_matrix_real_readers_and_scope_outcomes(tmp_path):
    """Portable construction check; the separately selected Windows run is native proof."""
    from workflowy_mcp import server
    from windows_semantic_qualification import diagnostic_matrix
    result = asyncio.run(diagnostic_matrix(server, tmp_path))
    assert result['product_paths']['server'] == server.__file__


def test_reconcile_diagnostic_matrix_real_driver_and_failure_reentry(tmp_path):
    """Actual driver/disk boundary on Linux, not native/installed job acceptance."""
    from windows_semantic_qualification import reconcile_diagnostic_matrix
    asyncio.run(reconcile_diagnostic_matrix(tmp_path))


def test_public_diagnostic_family_keeps_finalizer_provenance_and_failure_policy(tmp_path):
    """Public-family software on Linux; not another native or installed acceptance run."""
    from workflowy_mcp import server
    from windows_semantic_qualification import public_diagnostic_matrix
    result = asyncio.run(public_diagnostic_matrix(server, tmp_path))
    assert len(result['rows']) == 4


def test_seal_command_exports_the_selected_observer_python(tmp_path, monkeypatch):
    """The actual shell launcher must not select its primary-checkout fallback."""
    import sys
    descriptor = {'container': 'private', 'seals_dock': 'private', 'programs': [
        {'core': str(number), 'archived': number >= 2} for number in range(4)]}
    (tmp_path / 'fixture-programs.json').write_text(json.dumps(descriptor))
    seen = {}
    def observe(argv, **kwargs):
        seen.update(kwargs['env'])
        kwargs['stdout'].close()
        kwargs['stderr'].close()
        raise RuntimeError('before child execution')
    monkeypatch.setattr(clients.subprocess, 'Popen', observe)
    with pytest.raises(RuntimeError, match='before child execution'):
        asyncio.run(clients.seal_command(tmp_path, 'http://192.0.2.1:19876/mcp', tmp_path, 0))
    assert seen['OC_PY'] == sys.executable


def test_saved_native_diagnostic_full_results_and_journals():
    """Explicit saved verification, never another native execution or a tree transfer."""
    from windows_semantic_qualification import verify_diagnostic_matrix, verify_reconcile_diagnostics
    value = os.environ.get('NEXUS_DIAGNOSTIC_SAVED_RECORD')
    if not value:
        pytest.skip('explicit saved native diagnostic input required')
    record = json.loads(Path(value).read_text(encoding='utf-8'))
    verify_diagnostic_matrix(record['d1'])
    verify_reconcile_diagnostics(record['u07'])


def test_saved_native_observers_require_attempts_unknown_and_independent_work():
    """Saved detector sensitivity only; never another native execution."""
    from copy import deepcopy
    source = os.environ.get('NEXUS_OBSERVER_SAVED_RECORD')
    companion = os.environ.get('NEXUS_WSL_COMPANION_ROOT')
    if not source or not companion:
        pytest.skip('explicit saved observer and companion sources required')
    sys.path.insert(0, str(Path(companion) / 'scripts'))
    from test_observer_budget_real import verify_native_observers
    record = json.loads(Path(source).read_text())
    verify_native_observers(record)
    for mutate in (
        lambda value: value['socket'].update(exit=0),
        lambda value: value.update(accepted_work_still_held=False),
        lambda value: value['drain']['http'].update(context_restored=False),
        lambda value: value['outage']['sdk-reopen'].update(attempts=[]),
        lambda value: value['unbounded'].update(completed_after_expiry=False),
        lambda value: value['outage_witness'].update(connection_refused=False, connection_timed_out=False),
        lambda value: value['drain_cleanup'].update(http_closed=False),
        lambda value: value['client_lifetimes']['outage'].update(http=value['client_lifetimes']['drain']['http']),
    ):
        corrupted = deepcopy(record)
        mutate(corrupted)
        with pytest.raises(AssertionError):
            verify_native_observers(corrupted)


def test_native_observer_setup_closes_both_actual_contexts_on_read_failure(monkeypatch, tmp_path):
    """Portable ownership control only; neither mock is native adapter evidence."""
    calls = []
    class Peer:
        def __init__(self, lightweight=False):
            self.kind = 'sdk' if lightweight else 'http'
        async def __aenter__(self):
            calls.append(('open', self.kind))
            return self
        async def __aexit__(self, *args):
            calls.append(('close', self.kind))
        async def read_note_text(self, handle):
            calls.append(('read', self.kind, handle))
            raise RuntimeError('private setup read failed')
    monkeypatch.setitem(sys.modules, 'oc_common', types.SimpleNamespace(WorkflowyHTTP=Peer))
    monkeypatch.setitem(sys.modules, 'oc_view', types.SimpleNamespace(Workflowy=Peer))
    with pytest.raises(RuntimeError, match='private setup read failed'):
        asyncio.run(clients.observer_clients(tmp_path, 'private-handle'))
    assert calls == [('open', 'http'), ('open', 'sdk'), ('read', 'http', 'private-handle'),
                     ('close', 'sdk'), ('close', 'http')]


@pytest.mark.parametrize('held', [False, True])
def test_observer_private_upstream_supplies_live_node_data_without_replacing_reader(monkeypatch, tmp_path, held):
    """Private provider and original-read hold construction; native proof stays separate."""
    import windows_fixture_hooks
    monkeypatch.setenv('D2_OBSERVER_QUALIFICATION', '1')
    for key in ('D2_NATIVE_WSL', 'D2_OUTPUT_QUALIFICATION', 'D2_SEMANTIC_QUALIFICATION',
                'D2_WHOLE_WORK_QUALIFICATION', 'D2_BROKER_QUALIFICATION', 'D2_DIAGNOSTIC_QUALIFICATION'):
        monkeypatch.delenv(key, raising=False)
    row = {'id': 'private-id', 'name': 'Private node', 'note': 'Exact private note 雪\nsecond line'}
    first = {'id': 'ordinary-id', 'name': 'Ordinary node'}
    peer = types.SimpleNamespace(_client=None, base_url='https://127.0.0.1:9', _nodes_export_cache={'nodes': [row]})
    server = types.SimpleNamespace(get_client=lambda: peer, WorkFlowyClient=type('Client', (), {}),
                                   mcp=types.SimpleNamespace(tool=lambda **kwargs: lambda function: function))
    lifecycle = {'phase': 'running', 'active_work': 1}
    server.daemon_lifecycle = types.SimpleNamespace(active_lifecycle=lambda: types.SimpleNamespace(snapshot=lambda: dict(lifecycle)))
    (tmp_path / 'fixture-programs.json').write_text(json.dumps({'programs': [first, {'id': row['id']}] if held else [{'id': row['id']}]}))
    windows_fixture_hooks.configure(server, tmp_path)
    assert server.get_client() is peer and server.get_client()._client is peer._client
    async def run():
        try:
            if held:
                (tmp_path / 'observer-arm-original').write_text('private held-read control')
            task = asyncio.create_task(peer._client.get('/nodes/private-id'))
            if held:
                await clients.await_file(tmp_path / 'observer-original-entered.json', 2)
                assert not task.done()
                lifecycle['phase'] = 'draining'
                (tmp_path / 'observer-release-original').write_text('ordinary control release')
            response = await task
            assert response.json() == {'node': row}
            if held:
                witness = json.loads((tmp_path / 'observer-original-released.json').read_text())
                assert witness['entered_qpc'] <= witness['released_qpc'] and witness['pid'] == os.getpid()
                assert not (tmp_path / 'observer-arm-original').exists()
                assert (await peer._client.get('/nodes/private-id')).json() == {'node': row}
                assert json.loads((tmp_path / 'observer-original-released.json').read_text()) == witness
            with pytest.raises(AssertionError, match='unexpected private observer'):
                await peer._client.get('/nodes/not-the-fixture')
        finally:
            await peer._client.aclose()
    asyncio.run(run())
    assert all(json.loads(line)['node'] == row for line in (tmp_path / 'observer-upstream.jsonl').read_text().splitlines())


def test_observer_fixture_jobs_keep_real_durable_status_until_body_release(monkeypatch, tmp_path):
    """Inert admitted body construction with the real durable store, not Cartographer execution."""
    import windows_fixture_hooks
    from workflowy_mcp import generic_jobs
    monkeypatch.setenv('D2_OBSERVER_QUALIFICATION', '1')
    for name in ('D2_NATIVE_WSL', 'D2_OUTPUT_QUALIFICATION', 'D2_SEMANTIC_QUALIFICATION',
                 'D2_WHOLE_WORK_QUALIFICATION', 'D2_BROKER_QUALIFICATION', 'D2_DIAGNOSTIC_QUALIFICATION'):
        monkeypatch.delenv(name, raising=False)
    tools, tasks = {}, []
    def register(name):
        def keep(function):
            tools[name] = function
            return function
        return keep
    def spawn(label, body):
        task = asyncio.create_task(body)
        tasks.append(task)
        return task
    lifecycle = types.SimpleNamespace(spawn_admitted_child=spawn, track_background_task=lambda *args: None,
                                    snapshot=lambda: {'phase': 'running', 'active_work': len(tasks)})
    server = types.SimpleNamespace(mcp=types.SimpleNamespace(tool=register), get_client=lambda: None,
        WorkFlowyClient=type('Client', (), {}), daemon_lifecycle=types.SimpleNamespace(active_lifecycle=lambda: lifecycle))
    store = generic_jobs.GenericJobStore(tmp_path / 'jobs', 'private-observer', 'private-instance')
    monkeypatch.setattr(generic_jobs, 'generic_job_store', lambda: store)
    windows_fixture_hooks.configure(server, tmp_path)
    assert 'd2_observer_job' in tools
    async def run():
        held = await tools['d2_observer_job']('held')
        completed = await tools['d2_observer_job']('completed')
        assert (await store.lookup(held['job_id']))['status'] == 'running' and not tasks[0].done()
        assert (await store.lookup(completed['job_id']))['status'] == 'completed'
        (tmp_path / 'observer-release-jobs').write_text('ordinary fixture body release')
        await asyncio.gather(*tasks)
        record = await store.lookup(held['job_id'])
        assert record['status'] == 'completed' and record['result'] == {'fixture_body': 'held', 'effects': 0}
        assert all(json.loads((tmp_path / (row['job_id'] + '.json')).read_text())['persisted']['status'] == 'completed'
                   for row in (held, completed))
    asyncio.run(run())
