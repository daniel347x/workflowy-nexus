"""Portable scanner detector controls, not native or installed execution."""
import copy
import os
from pathlib import Path

import pytest

from windows_seal_scan_qualification import verify_scan


def scan_model():
    status = {"running": False, "error": None, "as_of": 100, "notes_as_of": 101,
              "programs": [{"archived": False, "error": None}, {"archived": True, "error": None}], "seal_notes": []}
    failure = {**copy.deepcopy(status), "error": "injected failure"}
    return {"actual_seal_scan_run_once": True, "real_child": True, "summaries": ["seal scan: model"],
            "status": status, "answer": copy.deepcopy(status), "children": [{"exit_code": 0}],
            "argv": ["nice", "-n", "19", "bash", "private/oc.sh", "seal", "--unsealed", "--json", "--seal-notes"],
            "injected_child_failure": {"answer": failure, "summaries": ["seal scan failed: model"],
                "kind": "injected child return, not native failure execution"}}


@pytest.mark.parametrize("fault", ["none", "cli-only", "extra-summary", "lost-row", "status", "child", "lost-last-good"])
def test_actual_scanner_oracle_rejects_cli_equivalence_and_missing_facts(fault):
    record = scan_model()
    if fault == "cli-only": record["actual_seal_scan_run_once"] = False
    elif fault == "extra-summary": record["summaries"].append("another summary")
    elif fault == "lost-row": record["status"]["programs"].pop()
    elif fault == "status": record["status"]["running"] = True
    elif fault == "child": record["children"][0]["exit_code"] = 1
    elif fault == "lost-last-good": record["injected_child_failure"]["answer"]["programs"] = []
    if fault == "none": verify_scan(record, 2, 1)
    else:
        with pytest.raises(AssertionError): verify_scan(record, 2, 1)


def test_actual_failing_cli_child_retains_pinned_last_good(tmp_path):
    """Real CLI exit/interpreter plus saved last-good replay, not Windows execution."""
    from windows_seal_scan_qualification import run_failure, verify_failure
    seed = os.environ.get('NEXUS_SEAL_FAILURE_SEED')
    if not seed:
        pytest.skip('explicit pinned real CLI seed required')
    companion = Path(os.environ['NEXUS_WSL_COMPANION_ROOT'])
    record = run_failure(companion, tmp_path / 'failure.json', Path(seed))
    broken = copy.deepcopy(record)
    broken['after']['programs'] = []
    with pytest.raises(AssertionError):
        verify_failure(broken)
    broken = copy.deepcopy(record)
    broken['python_records'] = []
    with pytest.raises(AssertionError):
        verify_failure(broken)
    evidence = Path(os.environ['NEXUS_SEAL_FAILURE_EVIDENCE'])
    evidence.write_bytes((tmp_path / 'failure.json').read_bytes())
