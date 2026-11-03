"""Frozen-method RT-0 supervisor. Test observations, never product deadlines.

Every sample owns one exact subprocess; no daemon, transport, recovery loop or
shared measurement service. Candidate runs reuse this module and the method,
changing only the selected cut source directory and the run label.
"""

from __future__ import annotations

from datetime import datetime, timezone
import hashlib
import importlib.metadata
import json
import os
from pathlib import Path
import platform
import shutil
import statistics
import subprocess
import sys
import time

from archive_u0.fixtures import FixtureError, file_sha256, load_manifest

CUT_PIN = "b6a33fb00d48645a7d276d2a16ef37e4628a9b70"
CUT_SHA = "115a4f9e0c6ccbf784d1994c42b349b7117fc561a649b3a44b86b2bb3574528b"
SOURCE_FILES = ("oc_archive_cut.py", "oc_view.py", "oc_history_settings.py", "oc_client.py", "oc_binding.py",
                "oc_claude_view.py", "oc_ledger.py", "workflowy_invocation.py")
PROGRAMS = {"MCI": "[ap:Z362II]", "Sample Swarm": "[ap:76BXW7]"}
PHASES = ("fixture_read_hash", "fixture_parse", "fixture_validation", "warm_start", "root_note_dispatch",
          "root_note_serialize", "root_note_parse", "ancestors_dispatch", "ancestors_serialize", "ancestors_parse",
          "peek_dispatch", "peek_handler", "peek_serialize", "peek_parse", "state_note_dispatch",
          "state_note_serialize", "state_note_parse", "read_program_total", "plan_cut", "read_and_plan_total",
          "export_session_block", "export_mci", "store_cold_load", "first_include_read")


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def write_json(path: Path, value: dict) -> None:
    temporary = path.with_name(path.name + ".tmp")
    temporary.write_text(json.dumps(value, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    temporary.replace(path)


def companion_hashes(directory: Path) -> dict:
    return {name: file_sha256(directory / name) for name in SOURCE_FILES}


def frozen_method(root: Path) -> dict:
    source = json.loads((root / "baseline/nexus-source.json").read_text())
    manifest = load_manifest(root)
    companion = root / "baseline/companion-b6a33fb/scripts"
    hashes = companion_hashes(companion)
    if hashes["oc_archive_cut.py"] != CUT_SHA:
        raise FixtureError("pinned B0 companion cut byte hash mismatch")
    return {
        "schema": "archive-u0-rt0-method/1", "evidence": "WSL development only, not Windows/product qualification",
        "source": source, "companion_pin": CUT_PIN, "companion_hashes": hashes,
        "fixture_pins": {fid: manifest["fixtures"][fid]["files"] for fid in ("F2", "F3")},
        "snapshot_timestamp_utc": "2026-11-03T08:41:24.035073Z",
        "harness_hashes": {name: file_sha256(Path(__file__).with_name(name)) for name in ("rt0.py", "rt0_child.py")},
        "samples_per_group": 3, "warmup_samples": 0,
        "cold_definition": "new Python process and client/lineage per sample; no OS page-cache flush; first process-cache read after warm-start",
        "observation_bound_s": 300, "bound_basis": "entire child lifetime after spawn, including fixture verification/import/warm-start",
        "observer_poll_s": 0.25, "cleanup_join_s": 5,
        "bound_disposition": "kill only the exact owned Popen PID, join, preserve progress; did not finish within 300 s is censored, never skipped",
        "program_order": list(PROGRAMS), "other_group_order": ["export", "store"],
        "phases": list(PHASES),
        "timed_work": "fixture read/hash, JSON parse and validation separate; warm-start includes isolated lineage write/adoption; registered dispatch plus separate peek core handler, serialization and client parse; exact cut read_program and plan_cut; ordered file exports; store cold overlay then first include read",
        "total_overhead": "read/plan totals include the small progress-file observation writes; core-handler timers exclude those writes; imports and fixture preparation are separate",
        "wire": "in-process registered handlers plus JSON serialization; no MCP transport, call_with_recovery, daemon process or Windows",
        "live_read_substitute": "get_node returns fixture WorkFlowyNode with note HTML-escaped once; production read decoder runs; notes must equal frozen semantic bytes",
        "vocabulary": {"note_session_tags": ["wfy-ns", "mealplan-docks"], "global_tags": [],
                       "note_session_local_postfixes": ["local"], "note_session_favorite_postfixes": ["fav"],
                       "note_session_deprecated_postfixes": ["deprecated"]},
        "include_query": {"root_handle": "adee3c89-5cf4-4c77-8887-a7c08b28f5cf", "query": "[ap:IQRW9K]",
                          "literal": True, "max_matches": 20, "include_archives": True},
        "include_query_window": "fixed report page (20 matching lines), not a product cap; corpus/store never sampled",
        "envelope": {"finite": "candidate median <= B0 max + max(B0 range, 0.10 * B0 median, 0.005 seconds)",
                     "range_fraction": 0.10, "absolute_floor_s": 0.005,
                     "censored": "no fabricated median/range; candidate completion is an observed improvement, two censored runs are inconclusive",
                     "changed_outcome": "raise/completion changes require purpose-weighted disposition, never a same-work timing pass",
                     "regression": "report for purpose-weighted disposition; this is not a product timeout or refusal"},
        "environment": {"python": sys.version, "platform": platform.platform(), "machine": platform.node(),
                        "dependencies": {name: importlib.metadata.version(name) for name in ("fastmcp", "pydantic", "PyYAML", "httpx")},
                        "code_storage": "NEXUS and harness ext4 runner clone; pinned companion source DrvFs, loaded before timed operation",
                        "fixture_storage": "canonical DrvFs /mnt/e", "background_load": "/proc/loadavg at start and end of every sample"},
    }


def freeze_method(root: Path) -> dict:
    method = frozen_method(root)
    path = root / "baseline/rt0-method.json"
    if path.exists():
        if json.loads(path.read_text()) != method:
            raise FixtureError("RT-0 method already frozen with different bytes; do not repick a method after measurements")
    else:
        write_json(path, method)
        path.chmod(0o444)
        write_json(root / "baseline/rt0-method-freeze.json", {"method_sha256": file_sha256(path), "frozen_at_utc": utc_now()})
    return method


def phase_summary(samples: list[dict], phase: str, method: dict) -> dict:
    rows = [sample.get("phases", {}).get(phase, {}) for sample in samples]
    values = [row["elapsed_s"] for row in rows if row.get("status") in ("complete", "raised")]
    summary = {"n": len(values), "raised": sum(row.get("status") == "raised" for row in rows),
               "did_not_finish": sum(row.get("status") == "started" for row in rows),
               "not_reached": sum(not row for row in rows), "median_s": None, "range_s": None, "upper_envelope_s": None}
    if values:
        lo, hi, median = min(values), max(values), statistics.median(values)
        summary.update(median_s=median, range_s=[lo, hi], upper_envelope_s=hi + max(
            hi - lo, method["envelope"]["range_fraction"] * median, method["envelope"]["absolute_floor_s"]))
    return summary


def summarize(samples: list[dict], method: dict) -> dict:
    groups = {}
    for sample in samples:
        groups.setdefault(sample["group"], []).append(sample)
    return {group: {phase: phase_summary(rows, phase, method) for phase in PHASES
                    if any(phase in row.get("phases", {}) for row in rows)} for group, rows in groups.items()}


def compare_runs(baseline: dict, candidate: dict) -> dict:
    comparisons = {}
    for group, phases in baseline["summary"].items():
        comparisons[group] = {}
        for phase, before in phases.items():
            after = candidate["summary"].get(group, {}).get(phase, {})
            if not after:
                status = "not_reached"
            elif before.get("raised", 0) != after.get("raised", 0):
                status = "outcome_changed_requires_disposition"
            elif before["did_not_finish"]:
                status = "inconclusive_censored" if after["did_not_finish"] else "completed_against_censored_B0"
            elif after["did_not_finish"] or after["n"] != before["n"]:
                status = "incomplete_candidate"
            else:
                status = "within_frozen_envelope" if after["median_s"] <= before["upper_envelope_s"] else "outside_frozen_envelope"
            comparisons[group][phase] = {"status": status, "B0": before, "candidate": after}
    return comparisons


def observe_child(command: list[str], directory: Path, *, bound: float, poll: float, cleanup_join: float) -> dict:
    """One synchronous owned-process observer; a censor is evidence, not a pass."""
    import psutil

    started = time.monotonic()
    before = Path("/proc/loadavg").read_text().strip()
    with (directory / "child.log").open("wb") as log:
        process = subprocess.Popen(command, stdout=log, stderr=subprocess.STDOUT, env=os.environ.copy())
        identity = {"pid": process.pid, "created_at": psutil.Process(process.pid).create_time(), "started_utc": utc_now(),
                    "loadavg_start": before, "command": command}
        write_json(directory / "observer.json", identity)
        peak = 0
        censored = False
        try:
            while process.poll() is None:
                remaining = bound - (time.monotonic() - started)
                if remaining <= 0:
                    censored = True
                    process.kill()  # exactly the Popen PID owned by this sample
                    break
                try:
                    peak = max(peak, psutil.Process(process.pid).memory_info().rss)
                except psutil.NoSuchProcess:
                    pass
                try:
                    process.wait(timeout=min(poll, remaining))
                except subprocess.TimeoutExpired:
                    pass
            process.wait(timeout=cleanup_join)
        finally:
            if process.poll() is None:
                process.kill()
                process.wait(timeout=cleanup_join)
    progress = directory / "progress.json"
    result = json.loads(progress.read_text()) if progress.exists() else {"phases": {}, "status": "harness_error", "error": "child left no progress"}
    result.update(identity, exit_code=process.returncode, observed_wall_s=time.monotonic() - started,
                  ended_utc=utc_now(), loadavg_end=Path("/proc/loadavg").read_text().strip(),
                  peak_rss_observed_bytes=max(peak, result.get("peak_rss_bytes", 0)), censored=censored)
    if censored:
        result.update(status="observation_bound", observation=f"did not finish within {bound:g} s")
    elif process.returncode != 0:
        result["status"] = "harness_error"
    runtime = directory / "runtime"
    if runtime.exists():
        shutil.rmtree(runtime)  # only this exact owned sample's isolated lineage/runtime
    result["owned_runtime_removed"] = not runtime.exists()
    write_json(directory / "sample.json", result)
    return result


def run_campaign(root: Path, *, cut_directory: Path, label="B0") -> dict:
    method_path = root / "baseline/rt0-method.json"
    if not method_path.exists():
        raise FixtureError("freeze rt0-method.json with method_lane.py before measuring")
    method = json.loads(method_path.read_text())
    method_hash = file_sha256(method_path)
    freeze = json.loads((root / "baseline/rt0-method-freeze.json").read_text())
    if freeze["method_sha256"] != method_hash:
        raise FixtureError("method no longer matches the pre-measurement freeze receipt")
    path = root / "baseline" / ("rt0-receipt.json" if label == "B0" else f"rt0-{label}-receipt.json")
    if not path.resolve().is_relative_to((root / "baseline").resolve()):
        raise FixtureError("receipt label escapes isolated baseline directory")
    if path.exists():
        raise FixtureError(f"receipt already exists; preserve it rather than rerun: {path}")
    source = json.loads((root / "baseline/nexus-source.json").read_text())
    if label == "B0" and source != method["source"]:
        raise FixtureError("B0 source provenance changed after the method was frozen")
    for name, expected in method["harness_hashes"].items():
        if file_sha256(Path(__file__).with_name(name)) != expected:
            raise FixtureError(f"frozen harness hash mismatch: {name}")
    for pins in method["fixture_pins"].values():
        for pin in pins:
            if file_sha256(root / pin["path"]) != pin["sha256"]:
                raise FixtureError(f"baseline input hash mismatch: {pin['path']}")
    cut_hashes = companion_hashes(cut_directory)
    if label == "B0" and cut_hashes != method["companion_hashes"]:
        raise FixtureError("B0 companion source no longer matches frozen source hashes")
    run_id = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%f")
    run_dir = root / "baseline/samples" / run_id
    run_dir.mkdir(parents=True)
    samples = []
    order = []
    for n in range(method["samples_per_group"]):
        order.extend(("program", name, n) for name in method["program_order"])
    for n in range(method["samples_per_group"]):
        order.extend((kind, kind, n) for kind in method["other_group_order"])
    for kind, group, n in order:
        directory = run_dir / f"{len(samples):02d}-{kind}-{n}"
        directory.mkdir()
        config = {"root": str(root), "method_path": str(method_path), "method_sha256": method_hash,
                  "sample_directory": str(directory), "cut_directory": str(cut_directory), "kind": kind,
                  "group": group, "sample": n, "program": PROGRAMS.get(group), "label": label, "cut_hashes": cut_hashes}
        write_json(directory / "config.json", config)
        command = [sys.executable, "-m", "archive_u0.rt0_child", str(directory / "config.json")]
        env_path = os.pathsep.join([str(Path(__file__).resolve().parents[1]), *sys.path])
        old = os.environ.get("PYTHONPATH")
        os.environ["PYTHONPATH"] = env_path
        try:
            result = observe_child(command, directory, bound=method["observation_bound_s"],
                                   poll=method["observer_poll_s"], cleanup_join=method["cleanup_join_s"])
        finally:
            if old is None:
                os.environ.pop("PYTHONPATH", None)
            else:
                os.environ["PYTHONPATH"] = old
        result.update(group=group, kind=kind, sample=n, sample_path=str(directory / "sample.json"))
        samples.append(result)
        if result["status"] == "harness_error":
            break  # an invalid harness run is not a baseline sample or a green lane
    receipt = {"schema": "archive-u0-rt0-receipt/1", "label": label, "method": str(method_path), "method_sha256": method_hash,
               "method_freeze": freeze,
               "source": source,
               "companion_cut_source": str(cut_directory), "companion_hashes": cut_hashes,
               "environment": method["environment"], "fixture_pins": method["fixture_pins"],
               "samples": samples, "summary": summarize(samples, method), "run_directory": str(run_dir),
               "valid_observation_run": len(samples) == len(order) and not any(s["status"] == "harness_error" for s in samples)}
    assert file_sha256(method_path) == method_hash
    if label != "B0":
        receipt["comparison"] = compare_runs(json.loads((root / "baseline/rt0-receipt.json").read_text()), receipt)
    write_json(path, receipt)
    return receipt
