"""Portable detector/apparatus controls, explicitly not native product proof."""
import json
from pathlib import Path

import pytest

import windows_output_qualification as qualification


QUALIFICATION_PATH = Path(qualification.__file__)
RESTART_PATH = QUALIFICATION_PATH.with_name("windows_restart_real.ps1")
WSL_TEST_PATH = QUALIFICATION_PATH.with_name("test_windows_daemon_fixes_real.py")


def checkpoint():
    channel = {"handle": 11, "crt_handle": 11, "granted_access": 0x100084,
               "file_id_hex": "one-file", "path": r"C:\private\workflowy-mcp-server-123.log"}
    return {"pid": 123, "console_oracles": {"no_console": True, "get_console_process_list_count": 0,
                "get_console_process_list_error": 6, "fresh_conout_opened": False, "fresh_conout_error": 6}, "server_imported": False,
            "output_imported": False, "dont_write_bytecode": True,
            "channels": {"stdout": channel, "stderr": {**channel, "handle": 12, "crt_handle": 12}},
            "read_lifetime_handles": [{"handle": 13, "granted_access": 0x100081, "inheritable": False}],
            "initial_streams": {"stdout": {"raw_type": "FileIO"}},
            "delete_file_succeeded": False, "delete_file_error": 32}


@pytest.mark.parametrize("fault", ["none", "console", "overwriting", "same-slot", "different-file",
    "wrong-pid", "crt", "lifetime", "delete", "consoleio", "early-server", "early-output", "bytecode",
    "stale-list-claim", "stale-conout-claim"])
def test_checkpoint_requires_actual_file_and_both_console_facts(tmp_path, fault):
    row = checkpoint()
    if fault == "console":
        row["console_oracles"]["no_console"] = False
    elif fault == "overwriting":
        row["channels"]["stdout"]["granted_access"] |= 2
    elif fault == "same-slot":
        row["channels"]["stderr"]["handle"] = 11
    elif fault == "different-file":
        row["channels"]["stderr"]["file_id_hex"] = "other"
    elif fault == "wrong-pid":
        row["channels"]["stdout"]["path"] = "workflowy-mcp-server-999.log"
    elif fault == "crt":
        row["channels"]["stdout"]["crt_handle"] = 99
    elif fault == "lifetime":
        row["read_lifetime_handles"] = []
    elif fault == "delete":
        row["delete_file_succeeded"] = True
    elif fault == "consoleio":
        row["initial_streams"]["stdout"]["raw_type"] = "_WindowsConsoleIO"
    elif fault == "early-server":
        row["server_imported"] = True
    elif fault == "early-output":
        row["output_imported"] = True
    elif fault == "bytecode":
        row["dont_write_bytecode"] = False
    elif fault == "stale-list-claim":
        row["console_oracles"]["get_console_process_list_count"] = 1
    elif fault == "stale-conout-claim":
        row["console_oracles"]["fresh_conout_opened"] = True
    ready = tmp_path / "output-bootstrap-123.ready"
    ready.write_text(json.dumps(row))
    if fault != "none":
        with pytest.raises(AssertionError):
            qualification.service_checkpoints(tmp_path)
        assert not ready.with_suffix(".go").exists()
    else:
        qualification.service_checkpoints(tmp_path)
        qualification.service_checkpoints(tmp_path)  # Idempotent, not another native sample.
        ack = json.loads((tmp_path / "output-bootstrap-123.ack.json").read_text())
        assert ack["acknowledged"] and len(ack["observed_checkpoint_sha256"]) == 64


def synthetic_file(lane):
    """A detector input, not a fake native receipt or a production-output pass."""
    markers = ["U02-PRE-ADOPTION-OUT", "U02-PRE-ADOPTION-ERR", "U02-SERVER-EVENT", "U02-CLIENT-EVENT",
        "U02-SERVER-WRAPPER", "U02-CLIENT-WRAPPER", "U02-ROOT", "U02-RETAINED-HANDLER", "U02-LAST-RESORT",
        "U02-UVICORN-ERROR", "/U02-UNKNOWN-ACCESS", "U02-ASYNCIO", "U02-WARNING", "U02-PYTHON-OUT",
        "U02-PYTHON-ERR", "U02-DUNDER-OUT", "U02-DUNDER-ERR", "U02-CRT-OUT", "U02-CRT-ERR",
        "U02-SLOT-OUT", "U02-SLOT-ERR", "U02-THREAD-EXCEPTION", "U02-UNRAISABLE", "U02-PAUSE-WRITER",
        "U02-NATIVE-WHILE-MANAGED-PAUSED", "U02-AFTER-FILE-WORKER-FAULT", "U02-LATE-ADAPTER",
        "U02-LATE-RETAINED", "U02-LATE-STDHANDLE"]
    markers += [f"U02-RETAINED-{name}" for name in ("stdout", "stderr", "__stdout__", "__stderr__")]
    markers += [f"U02-{label}-TYPED-{method}=雪" for label in ("SERVER", "CLIENT")
                for method in ("info", "warning", "error", "exception")]
    data = ("\n".join(markers) + "\n").encode()
    data += b"U02-INVALID:\xff\x00\xfe\n" + b"daemon output file worker failure:\n"
    data += b"U02-LATE-CRT-ROW\n" * 10000
    data += b"U02-STRESS-000000\nU02-STRESS-000001\nU02-STRESS-000002\n"
    for label in ("ADOPTED", "RETAINED"):
        data += f"U02-FAULT-{label}-BEGIN\n".encode()
        data += b'  File "faulthandler-stack-private.py.txt", line 4, in frame\n' * (qualification.DUMP_THREADS * qualification.DUMP_DEPTH)
        data += f"U02-FAULT-{label}-END\n".encode()
    directory = lane / "logs"
    directory.mkdir()
    path = directory / "workflowy-mcp-server-123.log"
    path.write_bytes(data)
    (lane / "output-late-123.completed.json").write_text(json.dumps({"managed_retired": True,
        "console_oracles": {"no_console": True}}))
    return path


@pytest.mark.parametrize("fault", ["none", "missing-native", "duplicate-stress", "debug-emitted",
    "dump-truncated", "dump-frame-missing", "invalid-transcoded", "late-short", "late-not-retired"])
def test_independent_file_detector_rejects_missing_duplicate_or_silenced_rows(tmp_path, fault):
    path = synthetic_file(tmp_path)
    data = path.read_bytes()
    if fault == "missing-native":
        data = data.replace(b"U02-SLOT-ERR\n", b"")
    elif fault == "duplicate-stress":
        data += b"U02-STRESS-000002\n"
    elif fault == "debug-emitted":
        data += b"U02-SERVER-TYPED-debug=" + "雪\n".encode()
    elif fault == "dump-truncated":
        data = data.replace(b"U02-FAULT-RETAINED-END\n", b"")
    elif fault == "dump-frame-missing":
        data = data.replace(b"faulthandler-stack-", b"different-frame-", 1)
    elif fault == "invalid-transcoded":
        data = data.replace(b"\xff\x00\xfe", b"replacement")
    elif fault == "late-short":
        data = data.replace(b"U02-LATE-CRT-ROW\n", b"", 1)
    elif fault == "late-not-retired":
        (tmp_path / "output-late-123.completed.json").write_text(json.dumps({"managed_retired": False}))
    path.write_bytes(data)
    if fault == "none":
        result = qualification.verify_file(tmp_path, 123, records=3)
        assert result["independent_post_exit_readback"] and len(result["sha256"]) == 64
        assert len(result["faulthandler"]) == 2
        assert all(row["actual_occurrences"] == row["expected_occurrences"] for row in result["rows"])
    else:
        with pytest.raises(AssertionError):
            qualification.verify_file(tmp_path, 123, records=3)


def test_observer_no_longer_intercepts_a_mirror_or_rejects_initial_consoleio():
    source = QUALIFICATION_PATH.read_text()
    assert "class ObservedCtypes" not in source and "WriteConsoleW" not in source
    assert "native-write-rejected" not in source
    assert '_retained_handler = logging.StreamHandler(_retained["stderr"])' in source
    assert 'faulthandler.dump_traceback(file=stream, all_threads=True)' in source
    assert "release.wait()  # Test-only pause, releases the GIL." in source


def test_actual_product_route_keeps_u01_substitution_scoped_and_real_cim():
    source = RESTART_PATH.read_text()
    assert "if(-not $ProductionLaunch) {function Invoke-NexusStartStep" in source
    assert "Invoke-FixtureProductionCimRestart" in source
    assert "Invoke-NexusFixtureCimCreate $line 'production-cim-restart'" in source
    assert "scripts\\Start-WorkflowyNexusDaemon.ps1" in source
    assert "complete-overlay-$letter-before-execution" in source
    assert "winsta0\\" not in source.lower() and "Start-NexusOutputObservation" not in source


def test_wsl_oracle_uses_emitted_file_rows_not_console_or_unconditional_debug():
    source = WSL_TEST_PATH.read_text()
    assert "verify_file(scratch, pid)" in source
    assert 'set(boundary["retained_streams"].values()) == {"FileIO"}' in source
    assert "obsolete_initial_stream_attempts" not in source
    assert "accepted_utf16_units" not in source and "no_scrollback_overflow" not in source
