"""Test-only caller of the actual candidate SealScan, never a second scanner."""
from __future__ import annotations

import argparse
import asyncio
from contextlib import redirect_stdout
import hashlib
import io
import json
from pathlib import Path
import resource
import signal
import sys
import time


def verify_scan(record: dict, size: int, archived: int) -> None:
    """Keep actual child, full status, one summary and injected failure distinct."""
    assert record["actual_seal_scan_run_once"] and record["real_child"], "CLI equivalence is not SealScan"
    assert len(record["summaries"]) == 1 and record["summaries"][0].startswith("seal scan:"), "one published summary"
    status = record["status"]
    assert status == record["answer"] and not status["running"] and status["error"] is None
    assert len(status["programs"]) == size and sum(row["archived"] is True for row in status["programs"]) == archived
    assert all(row["error"] is None for row in status["programs"])
    assert status["as_of"] and status["notes_as_of"] and isinstance(status["seal_notes"], list)
    assert len(record["children"]) == 1 and record["children"][0]["exit_code"] == 0
    assert record["argv"][:4] == ["nice", "-n", "19", "bash"]
    assert record["argv"][-4:] == ["seal", "--unsealed", "--json", "--seal-notes"]
    failed = record["injected_child_failure"]
    assert failed["answer"]["programs"] == status["programs"] and failed["answer"]["as_of"] == status["as_of"]
    assert failed["answer"]["error"] and len(failed["summaries"]) == 1
    assert failed["kind"] == "injected child return, not native failure execution"


# @beacon[
#   id=windows-seal-scan-qualification@actual-run,
#   slice_labels=nexus-loading-flow,mci-harness,
#   kind=ast,
#   comment=Calls the actual companion SealScan.run_once and unchanged child through a private Library/endpoint while the installed native lane serves concurrent agents; retains full status one summary actual child identity source/counter/CPU facts and separately labeled injected last-good failure without starting the pane or a scanner thread.,
# ]
def run(companion: Path, output: Path) -> dict:
    """One real scanner object and normal child; no pane, model or native control."""
    import windows_wsl_clients as clients
    clients.record_self(output.parent, "actual-seal-scan")
    sys.path[:0] = [str(companion / "scripts"), str(companion / "transcription-pane")]
    import seal_queue
    before = asyncio.run(clients.client_read("http", companion, verb="cache.counters"))
    metrics_before = asyncio.run(clients.fixture_metrics(companion))
    children = []
    original_popen = seal_queue.subprocess.Popen

    def observed_popen(argv, **kwargs):
        child = original_popen(argv, **kwargs)
        identity = clients.pid_identity(child.pid)
        clients.write_json(output.parent / f"scanner-child-{child.pid}.json", identity)
        children.append((child, identity))
        return child

    scan = seal_queue.SealScan()
    text = io.StringIO()
    started = time.monotonic()
    cpu_before = resource.getrusage(resource.RUSAGE_CHILDREN)
    seal_queue.subprocess.Popen = observed_popen
    try:
        with redirect_stdout(text):
            answer = scan.run_once()
    finally:
        seal_queue.subprocess.Popen = original_popen
        for child, identity in children:
            if child.poll() is None:
                clients.signal_owned(identity, signal.SIGTERM)
                child.wait(timeout=10)
    cpu_after = resource.getrusage(resource.RUSAGE_CHILDREN)
    status = scan.status()
    real_completed = time.monotonic()
    after = asyncio.run(clients.client_read("http", companion, verb="cache.counters"))
    metrics_after = asyncio.run(clients.fixture_metrics(companion))
    failure = io.StringIO()
    scan.runner = lambda argv, deadline: (1, "", "fixture injected child failure")
    with redirect_stdout(failure):
        failed = scan.run_once()
    source = companion / "transcription-pane/seal_queue.py"
    record = {"actual_seal_scan_run_once": True, "real_child": True, "answer": answer, "status": status,
              "summaries": text.getvalue().splitlines(), "argv": scan.argv(True),
              "children": [{**identity, "exit_code": child.returncode} for child, identity in children],
              "duration_s": real_completed - started,
              "child_user_s": cpu_after.ru_utime - cpu_before.ru_utime,
              "child_system_s": cpu_after.ru_stime - cpu_before.ru_stime,
              "counters_before": before, "counters_after": after,
              "native_metrics_before": metrics_before, "native_metrics_after": metrics_after,
              "native_cpu_scope": "whole private daemon during concurrent agents, not scan-only attribution",
              "source": {"path": str(source), "sha256": hashlib.sha256(source.read_bytes()).hexdigest()},
              "injected_child_failure": {"kind": "injected child return, not native failure execution",
                  "answer": failed, "summaries": failure.getvalue().splitlines()},
              "result": {"ok": answer["error"] is None, "programs": answer["programs"]}}
    clients.write_json(output, record)
    print(text.getvalue(), end="", flush=True)
    return record


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--companion", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    run(args.companion, args.output)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
