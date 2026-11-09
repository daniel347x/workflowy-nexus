"""Portable scanner detector controls, not native or installed execution."""
import copy
import os
from pathlib import Path

import pytest

from windows_seal_scan_qualification import verify_native_failure, verify_scan


def counter_model(same_daemon=True):
    quiet = {"seen": 4, "emitted": 0, "debug_muted": 4, "cut": 0}
    return {"same_daemon": same_daemon,
            "export": {"live_cache_miss": quiet, "cached": quiet, "dirty_cache": quiet},
            "scry": {"resolved": quiet, "corrected": {"seen": 0, "emitted": 0, "debug_muted": 0, "cut": 0}},
            "export_reads_delta": 12, "export_emitted_delta": 0, "scry_emitted_delta": 0,
            "attribution": ("concurrent lane traffic included; emitted deltas asserted zero "
                            "only for the quiet-success D1 templates")}


def scan_model():
    status = {"running": False, "error": None, "as_of": 100, "notes_as_of": 101,
              "programs": [{"archived": False, "error": None}, {"archived": True, "error": None}], "seal_notes": []}
    failure = {**copy.deepcopy(status), "error": "injected failure"}
    return {"actual_seal_scan_run_once": True, "real_child": True, "summaries": ["seal scan: model"],
            "status": status, "answer": copy.deepcopy(status), "children": [{"exit_code": 0}],
            "argv": ["nice", "-n", "19", "bash", "private/oc.sh", "seal", "--unsealed", "--json", "--seal-notes"],
            "status_during_scan": {"running": True, "child_alive": True, "as_of": None, "programs": 0,
                                   "sampled_pid": 7},
            "counter_cells": counter_model(),
            "injected_child_failure": {"answer": failure, "summaries": ["seal scan failed: model"],
                "kind": "injected child return, not native failure execution"}}


@pytest.mark.parametrize("fault", ["none", "cli-only", "extra-summary", "lost-row", "status", "child", "lost-last-good",
                                   "during-idle", "during-stale-answer", "daemon-restart", "quiet-emitted"])
def test_actual_scanner_oracle_rejects_cli_equivalence_and_missing_facts(fault):
    record = scan_model()
    if fault == "cli-only": record["actual_seal_scan_run_once"] = False
    elif fault == "extra-summary": record["summaries"].append("another summary")
    elif fault == "lost-row": record["status"]["programs"].pop()
    elif fault == "status": record["status"]["running"] = True
    elif fault == "child": record["children"][0]["exit_code"] = 1
    elif fault == "lost-last-good": record["injected_child_failure"]["answer"]["programs"] = []
    elif fault == "during-idle": record["status_during_scan"]["running"] = False
    elif fault == "during-stale-answer": record["status_during_scan"]["as_of"] = 99
    elif fault == "daemon-restart": record["counter_cells"]["same_daemon"] = False
    elif fault == "quiet-emitted": record["counter_cells"]["export"]["cached"]["emitted"] = 1
    if fault == "none": verify_scan(record, 2, 1)
    else:
        with pytest.raises(AssertionError): verify_scan(record, 2, 1)


def failure_model():
    last_good = {"running": False, "error": None, "as_of": 100, "notes_as_of": 101,
                 "programs": [{"archived": False, "error": None}], "seal_notes": []}
    return {"kind": ("real CLI child failing against the real private daemon "
                     "with a deliberately wrong fake token"),
            "env_swapped_by_name": ["WORKFLOWY_BROKER_TOKEN"], "token_value_printed": False,
            "last_good_origin": "same-process real sweep, not a replay",
            "seeded_last_good": copy.deepcopy(last_good),
            "status_after": {**copy.deepcopy(last_good), "error": "the status scan gave no answer (exit 1): denied"},
            "status_during_scan": {"running": True, "child_alive": True, "programs": 1},
            "summaries": ["seal scan failed after 2.0 s: the status scan gave no answer; old answer retained (as of 100)"],
            "child_output": {"stdout": "", "stderr": "401 Unauthorized"},
            "child": {"pid": 9, "argv_tail": ["private/oc.sh", "seal", "--unsealed", "--json"],
                      "exit_code": 1, "forced_test_cleanup": False}}


@pytest.mark.parametrize("fault", ["none", "clean-exit", "silent-child", "lost-last-good", "summary-lost",
                                   "during-idle", "token-printed", "replayed-origin", "wrong-argv"])
def test_native_scanner_failure_keeps_real_child_and_pinned_last_good(fault):
    record = failure_model()
    if fault == "clean-exit": record["child"]["exit_code"] = 0
    elif fault == "silent-child": record["child_output"] = {"stdout": "", "stderr": ""}
    elif fault == "lost-last-good": record["status_after"]["programs"] = []
    elif fault == "summary-lost": record["summaries"] = []
    elif fault == "during-idle": record["status_during_scan"]["running"] = False
    elif fault == "token-printed": record["token_value_printed"] = True
    elif fault == "replayed-origin": record["last_good_origin"] = "saved replay"
    elif fault == "wrong-argv": record["child"]["argv_tail"] = ["seal", "--unsealed", "--json", "--C157-deliberate-invalid-option"]
    if fault == "none": verify_native_failure(record)
    else:
        with pytest.raises(AssertionError): verify_native_failure(record)


def test_saved_native_scanner_failure_keeps_real_child_and_pinned_last_good():
    """Independent readback of the one genuine wrong-token native CLI failure."""
    import json
    import os
    source = os.environ.get("NEXUS_NATIVE_SCANNER_FAILURE_RECORD")
    if not source:
        pytest.skip("explicit native scanner-failure record required")
    verify_native_failure(json.loads(Path(source).read_text(encoding="utf-8")))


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
