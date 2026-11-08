"""Shared hidden native orchestration; no production Start reaches the desktop."""
from __future__ import annotations

import json
import os
from pathlib import Path
import shutil
from uuid import uuid4

import pytest

from windows_fixture import run_controller, windows_path, scratch_root
from windows_fixture_runtime import verify_native_thread_censuses


def synthetic_native_thread_records(pid=10):
    """Model staged records only; no native execution claim."""
    records = []
    for stage, workers in (('earliest-file-graph', ()), ('pre-capture', ()),
                           ('post-capture', ((200, 'nexus-output-file'),)), ('late-finalization', ())):
        python_rows = [(100, 'MainThread'), *workers]
        records.append({'schema': 1, 'stage': stage, 'pid': pid,
            'native_thread_inventory_complete': True,
            'native_thread_scope': 'Toolhelp32 current-process census at one checkpoint; not continuous or post-exit',
            'native_thread_sample_qpc': 1234.5,
            'native_threads': [{'thread_id': ident, 'owner_process_id': pid, 'base_priority': 8,
                                'delta_priority': 0, 'is_current_thread': ident == 100}
                               for ident, _name in python_rows],
            'native_thread_ids': sorted(ident for ident, _name in python_rows),
            'native_thread_count': len(python_rows),
            'python_threads': [{'name': name, 'ident': ident, 'daemon': name != 'MainThread'}
                               for ident, name in python_rows]})
    return records


@pytest.mark.parametrize('fault', [None, 'missing-current', 'foreign-owner', 'duplicate-id', 'wrong-count',
    'worker-missing', 'worker-not-new', 'worker-not-native', 'incomplete', 'missing-stage'])
def test_native_thread_census_oracle_rejects_independent_corruptions(tmp_path, fault):
    records = synthetic_native_thread_records()
    if fault == 'missing-stage':
        records.pop()
    elif fault:
        after = records[2]
        if fault == 'missing-current':
            for row in after['native_threads']:
                row['is_current_thread'] = False
        elif fault == 'foreign-owner': after['native_threads'][0]['owner_process_id'] += 1
        elif fault == 'duplicate-id': after['native_threads'][1]['thread_id'] = 100
        elif fault == 'wrong-count': after['native_thread_count'] += 1
        elif fault == 'worker-missing':
            after['python_threads'].pop()
            after['native_threads'].pop()
            after['native_thread_ids'].pop()
            after['native_thread_count'] -= 1
        elif fault == 'worker-not-new':
            before = records[1]
            before['python_threads'].append({'name': 'nexus-output-file', 'ident': 200, 'daemon': True})
            before['native_threads'].append({'thread_id': 200, 'owner_process_id': 10, 'base_priority': 8,
                'delta_priority': 0, 'is_current_thread': False})
            before['native_thread_ids'].append(200)
            before['native_thread_count'] += 1
        elif fault == 'worker-not-native': after['native_thread_ids'].remove(200)
        elif fault == 'incomplete': after['native_thread_inventory_complete'] = False
    if fault:
        with pytest.raises(AssertionError):
            verify_native_thread_censuses(records, {10})
    else:
        summary = verify_native_thread_censuses(records, {10})
        assert summary['processes'][0]['output_worker_ident'] == 200


def test_saved_native_thread_censuses():
    """Verify explicitly selected actual census files, never another native run."""
    source = os.environ.get('NEXUS_NATIVE_THREAD_SAVED_ROOT')
    if not source:
        pytest.skip('explicit saved native-thread census root required')
    root = Path(source)
    expected = {int(path.name.split('-', 3)[2].split('.', 1)[0]) for path in root.glob('output-bootstrap-*.ready')}
    records = [json.loads(path.read_text(encoding='utf-8-sig')) for path in root.glob('output-census-*.json')]
    assert expected and records, 'saved native-thread root has no interpreter census evidence'
    verify_native_thread_censuses(records, expected)


# @beacon[
#   id=restart-safe@windows-detached-proof,
#   role=test_windows_detached_restart_update_real_daemon: hidden owned native restart proof,
#   slice_labels=nexus-loading-flow,nexus--daemon,
#   kind=ast,
#   comment=Runs the real coordinator's Windows-loopback neighbor behind the same hidden owner used by the WSL/reset lane; proves accepted work and interpreter/launcher exit before synthetic successors without presenting polite loopback closes as reset acceptance.,
# ]
def test_windows_detached_restart_update_real_daemon():
    native = os.environ.get("NEXUS_RESTART_NATIVE_PYTHON")
    source = os.environ.get("NEXUS_RESTART_SOURCE_ROOT")
    base = os.environ.get("NEXUS_RESTART_TEST_SCRATCH")
    if not (native and source and base):
        pytest.skip("native Windows fixture paths not supplied")
    if not shutil.which("pwsh.exe"):
        pytest.skip("PowerShell 7 Windows executable unavailable")
    scratch = scratch_root("NEXUS_RESTART_TEST_SCRATCH") / ("native-detached-" + uuid4().hex)

    def release_after_drain(path):
        # The admitted child observes its controller, not uvicorn stdout. This
        # remains valid when U02 routes access records to the canonical file.
        if (path / "drain-observed").exists():
            (path / "release-job").write_text("release")

    run_controller(Path(__file__).with_name("windows_restart_real.ps1"), scratch,
                   ["-SourceRoot", source, "-NativePython", native, "-Scratch", windows_path(scratch)],
                   budget=180, on_tick=release_after_drain)
    stdout = (scratch / "controller.stdout.log").read_text(encoding="utf-8-sig", errors="replace")
    stderr = (scratch / "controller.stderr.log").read_text(encoding="utf-8-sig", errors="replace")
    assert (scratch / "exit-code.txt").read_text().strip() == "0", stdout + stderr + f"\nEvidence: {scratch}"
    result = json.loads((scratch / "result.json").read_text(encoding="utf-8-sig"))
    assert result["old_exited"] and result["restart_exit"] == 0
    assert result["same_version_exited"] and result["revision_exit"] == 0
    assert result["old_launchers_exited"] and result["accepted_work_completed"]
    assert result["same_version"]["daemon"]["commit"] == "a" * 40
    assert result["successor"]["daemon"]["commit"] == "b" * 40
    assert result["old"]["instance_id"] != result["successor"]["instance_id"]
    windows = [json.loads(line) for line in (scratch / "window-witnesses.jsonl").read_text().splitlines()]
    assert windows and all(not row["visible_owned_pids"] for row in windows)
    print(f"D2 native hidden restart evidence: {scratch}")


# @beacon[
#   id=restart-safe@windows-production-launch-proof,
#   role=test_windows_production_start_restart_real_daemon: actual no-host bindings,
#   slice_labels=nexus-loading-flow,nexus--daemon,mci-harness,
#   kind=ast,
#   comment=Runs actual cold Start real-WMI SameVersion Restart and selected-revision Start without the U01 starter substitution; independently checks earliest inherited file rights lifetime two console oracles staged Toolhelp native-thread identities and entered late output through actual normal interpreter exits on the owned non-visible station.,
# ]
def test_windows_production_start_restart_real_daemon():
    """Loopback launch/file/exit proof, not the separate real WSL workload."""
    native = os.environ.get("NEXUS_RESTART_NATIVE_PYTHON")
    source = os.environ.get("NEXUS_RESTART_SOURCE_ROOT")
    if not (native and source and shutil.which("pwsh.exe")):
        pytest.skip("explicit native Windows dependency/source inputs unavailable")
    scratch = scratch_root("NEXUS_RESTART_TEST_SCRATCH") / ("production-launch-" + uuid4().hex)

    def release_after_drain(path):
        if (path / "drain-observed").exists():
            (path / "release-job").write_text("ordinary accepted-work release")

    run_controller(Path(__file__).with_name("windows_restart_real.ps1"), scratch,
        ["-SourceRoot", source, "-NativePython", native, "-Scratch", windows_path(scratch),
         "-ProductionLaunch", "-OutputQualification", "-OutputCensus"],
        budget=600, on_tick=release_after_drain)
    out = (scratch / "controller.stdout.log").read_text(encoding="utf-8-sig", errors="replace")
    err = (scratch / "controller.stderr.log").read_text(encoding="utf-8-sig", errors="replace")
    assert (scratch / "exit-code.txt").read_text().strip() == "0", out + err + str(scratch)
    result = json.loads((scratch / "result.json").read_text(encoding="utf-8-sig"))
    assert result["production_launch"] and not result["substituted_start_step"]
    assert result["framework_versions"]["frameworks"]["uvicorn"] == "0.54.0"
    assert result["old_exited"] and result["same_version_exited"] and result["accepted_work_completed"]
    assert result["old_exit_code"] == result["same_version_exit_code"] == 0
    exits = [json.loads(line) for line in (scratch / "actual-interpreter-exits.jsonl").read_text().splitlines()]
    assert len(exits) == 3 and all(row["exited"] and row["exit_code"] == 0 for row in exits)
    firsts = [json.loads(path.read_text()) for path in scratch.glob("output-bootstrap-*.ready")]
    assert len(firsts) == 3
    for row in firsts:
        assert row["console_oracles"]["no_console"] and not row["server_imported"] and not row["output_imported"]
        assert row["base_executable"].lower() == r"c:\users\danie\appdata\local\workflowy-nexus\python\3.13.7\python.exe"
        assert row["executable"].lower().startswith(str(scratch).replace("/mnt/c/", "c:/").replace("/", "\\").lower())
        assert row["read_lifetime_handles"] and row["delete_file_error"] == 32
        boundary = json.loads((scratch / f"output-boundary-{row['pid']}.json").read_text())
        assert not boundary["capture_errors"] and boundary["retired_attributes_absent"]
        late = json.loads((scratch / f"output-late-{row['pid']}.completed.json").read_text())
        assert late["managed_retired"] and late["console_oracles"]["no_console"]
        data = (scratch / "logs" / f"workflowy-mcp-server-{row['pid']}.log").read_bytes()
        for marker in (b"U02-PRE-ADOPTION-OUT\n", b"U02-PRE-ADOPTION-ERR\n", b"U02-LATE-ADAPTER\n",
                       b"U02-LATE-RETAINED\n", b"U02-LATE-STDHANDLE\n"):
            assert data.count(marker) == 1, (row["pid"], marker)
        assert data.count(b"U02-LATE-CRT-ROW\n") == 10000
    census_records = [json.loads(path.read_text(encoding='utf-8-sig')) for path in scratch.glob('output-census-*.json')]
    thread_oracle = verify_native_thread_censuses(census_records, {row['pid'] for row in firsts})
    (scratch / 'independent-native-thread-oracle.json').write_text(json.dumps(thread_oracle, indent=2))
    cim = json.loads((scratch / "production-cim-result.json").read_text(encoding="utf-8-sig"))
    assert cim["method"] == "real Win32_Process.Create" and not cim["substituted_start_step"]
    print(f"Actual production Start/CIM/Restart evidence: {scratch}")
