"""Test-only caller of the actual candidate SealScan, never a second scanner."""
from __future__ import annotations

import argparse
import asyncio
from contextlib import redirect_stdout
import hashlib
import io
import json
import os
from pathlib import Path
import resource
import signal
import sys
import time


def verify_failure(record):
    """A real failed CLI child must retain every saved last-good field and one summary."""
    before, after = record['before'], record['after']
    assert record['seed_kind'] == 'saved real CLI replay, not a new scanner success'
    assert record['child']['exit_code'] == 2 and not record['child']['forced_test_cleanup']
    assert record['child']['argv'][-1] == '--C114-deliberate-invalid-option'
    assert record['python_records']
    actual = [row for row in record['python_records'] if row['argv'][0].endswith('oc_seal.py')]
    assert len(actual) == 1 and actual[0]['executable'] == record['selected_python']
    assert before['error'] is None and before['programs']
    assert after['error'] and not after['running']
    assert {key: value for key, value in before.items() if key != 'error'} == {
        key: value for key, value in after.items() if key != 'error'}
    assert len(record['summaries']) == 1 and 'old answer retained' in record['summaries'][0]


# @beacon[
#   id=windows-seal-scan-qualification@actual-failed-child,
#   slice_labels=nexus-loading-flow,mci-harness,
#   kind=ast,
#   comment=Loads a pinned real CLI answer as an explicitly labeled replay then runs the actual SealScan child with a deliberate invalid argument; records its actual private interpreter and exit while full last-good fields and one failure summary survive without replaying the delivered 240-root sweep.,
# ]
def run_failure(companion: Path, output: Path, seed: Path):
    """Real WSL CLI failure; saved seed is not new native/scanner-success evidence."""
    import windows_wsl_clients as clients
    sys.path[:0] = [str(companion / 'scripts'), str(companion / 'transcription-pane')]
    import seal_queue
    selected_python = sys.executable
    data = seed.read_bytes()
    seed_cleanup = json.loads(seed.with_name('seal-0-cleanup.json').read_text())
    assert seed_cleanup['exit'] == 0 and not seed_cleanup['forced_test_cleanup']
    original_environment = dict(os.environ)
    env = clients.private_environment('http://192.0.2.1:19876/mcp', output.parent / 'child-home')
    env['OC_PY'] = selected_python
    boot = output.parent / 'child-boot'
    boot.mkdir()
    # This records selection before project imports; it supplies no product module.
    recorder = ("import json,os,pathlib,sys\n"
        "pathlib.Path(os.environ['C114_PYTHON_RECORDS'],str(os.getpid())+'.json').write_text("
        "json.dumps({'pid':os.getpid(),'executable':sys.executable,'argv':sys.argv}))\n")
    (boot / 'sitecustomize.py').write_text(recorder)
    records = output.parent / 'python-records'
    records.mkdir()
    env['PYTHONPATH'] = str(boot)
    env['C114_PYTHON_RECORDS'] = str(records)
    children = []
    child_output = {}
    original_popen = seal_queue.subprocess.Popen
    def observed_popen(argv, **kwargs):
        actual = [*argv, '--C114-deliberate-invalid-option']
        child = original_popen(actual, **kwargs)
        children.append((child, clients.pid_identity(child.pid), actual))
        original_communicate = child.communicate
        def communicate(*args, **options):
            out, err = original_communicate(*args, **options)
            child_output.update(stdout=out, stderr=err)
            return out, err
        child.communicate = communicate
        return child
    scan = seal_queue.SealScan(runner=lambda argv, deadline: (seed_cleanup['exit'], data.decode(), ''))
    text = io.StringIO()
    try:
        os.environ.clear()
        os.environ.update(env)
        with redirect_stdout(io.StringIO()):
            scan.run_once()  # Saved answer parsing only, not a new successful child.
        before = scan.status()
        scan.runner = seal_queue._child
        seal_queue.subprocess.Popen = observed_popen
        with redirect_stdout(text):
            after = scan.run_once()
    finally:
        seal_queue.subprocess.Popen = original_popen
        os.environ.clear()
        os.environ.update(original_environment)
        for child, identity, argv in children:
            if child.poll() is None:
                clients.signal_owned(identity, signal.SIGTERM)
                child.wait(timeout=10)
    assert len(children) == 1
    child, identity, argv = children[0]
    record = {'before': before, 'after': after, 'summaries': text.getvalue().splitlines(),
        'seed_kind': 'saved real CLI replay, not a new scanner success',
        'seed': str(seed), 'seed_sha256': hashlib.sha256(data).hexdigest(),
        'seed_interpreter_limit': 'Original incidental CLI environment is excluded from own-environment qualification.',
        'selected_python': selected_python,
        'child_output': child_output,
        'python_records': [json.loads(path.read_text()) for path in records.glob('*.json')],
        'child': {**identity, 'argv': argv, 'exit_code': child.returncode, 'forced_test_cleanup': False},
        'recorder_sha256': hashlib.sha256(recorder.encode()).hexdigest(),
        'source_sha256': hashlib.sha256((companion / 'transcription-pane/seal_queue.py').read_bytes()).hexdigest()}
    clients.write_json(output, record)
    verify_failure(record)
    return record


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
