"""TEST ONLY: observe actual no-host launch/adoption, emitted bytes and exit.

There is no output host, accepting console, mirror or replacement standard
handle. The earliest .pth checkpoint records the real inherited file graph;
the WSL custodian acknowledges those observations before imports continue.
"""
from __future__ import annotations

import ctypes
from ctypes import wintypes as w
import hashlib
import json
import os
from pathlib import Path
import sys
import time


STRESS_RECORDS = 130000
DUMP_THREADS = 40
DUMP_DEPTH = 90
MIN_DUMP_BYTES = 65536
_retained = {}
_retained_handler = None
_owner = None


def write_json(path, value):
    temporary = path.with_suffix(path.suffix + ".tmp")
    with temporary.open("w", encoding="utf-8") as stream:
        json.dump(value, stream, ensure_ascii=False, indent=2)
        stream.flush()
        os.fsync(stream.fileno())
    temporary.replace(path)


def await_observer(path):
    """A test observation budget only, never a product startup/work deadline."""
    deadline = time.monotonic() + 90
    while not path.exists():
        if time.monotonic() >= deadline:
            raise RuntimeError("test-only inherited-file checkpoint was not acknowledged")
        time.sleep(.01)


def file_graph():
    """Read actual native file identity/access/inheritance without rebinding."""
    import msvcrt
    from windows_fixture_runtime import native_output_inventory

    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.GetStdHandle.argtypes = [w.DWORD]
    kernel.GetStdHandle.restype = w.HANDLE
    kernel.GetHandleInformation.argtypes = [w.HANDLE, ctypes.POINTER(w.DWORD)]
    kernel.GetHandleInformation.restype = w.BOOL
    kernel.GetFileInformationByHandleEx.argtypes = [w.HANDLE, ctypes.c_int, ctypes.c_void_p, w.DWORD]
    kernel.GetFileInformationByHandleEx.restype = w.BOOL
    kernel.GetFinalPathNameByHandleW.argtypes = [w.HANDLE, w.LPWSTR, w.DWORD, w.DWORD]
    kernel.GetFinalPathNameByHandleW.restype = w.DWORD

    def describe(handle):
        identity = ctypes.create_string_buffer(24)  # FILE_ID_INFO, volume + 128-bit ID
        if not kernel.GetFileInformationByHandleEx(handle, 18, identity, len(identity)):
            raise ctypes.WinError(ctypes.get_last_error())
        flags = w.DWORD()
        if not kernel.GetHandleInformation(handle, ctypes.byref(flags)):
            raise ctypes.WinError(ctypes.get_last_error())
        name = ctypes.create_unicode_buffer(32768)
        if not kernel.GetFinalPathNameByHandleW(handle, name, len(name), 0):
            raise ctypes.WinError(ctypes.get_last_error())
        return {"handle": handle, "file_id_hex": identity.raw.hex(),
                "path": name.value, "inheritable": bool(flags.value & 1)}

    # native_output_inventory returns a basename within the owned lane.
    lane = Path(os.environ["NEXUS_FIXTURE_SCRATCH"])
    inventory_name = native_output_inventory("earliest-file-graph")
    inventory = json.loads((lane / inventory_name).read_text())
    handles = {item["handle"]: item for item in inventory["process_handles"]}
    channels = {}
    for number, name in ((1, "stdout"), (2, "stderr")):
        slot = kernel.GetStdHandle((-10 - number) & 0xffffffff)
        row = describe(slot)
        row.update(crt_handle=msvcrt.get_osfhandle(number), **{
            key: handles[slot][key] for key in ("granted_access", "handle_attributes")})
        channels[name] = row
    identity = channels["stderr"]["file_id_hex"]
    lifetime = []
    for item in inventory["process_handles"]:
        if item["granted_access"] & 1 and not item["handle_attributes"] & 2:
            try:
                row = describe(item["handle"])
            except OSError:
                continue  # An unrelated non-file handle, never a missing output row.
            if row["file_id_hex"] == identity:
                lifetime.append({**item, **row})
    actual_path = channels["stderr"]["path"]
    with open(actual_path, "rb") as viewer:
        live_read_bytes = len(viewer.read())
    kernel.DeleteFileW.argtypes = [w.LPCWSTR]
    kernel.DeleteFileW.restype = w.BOOL
    ctypes.set_last_error(0)
    deleted = bool(kernel.DeleteFileW(actual_path))
    delete_error = None if deleted else ctypes.get_last_error()
    return {"channels": channels, "read_lifetime_handles": lifetime,
            "ordinary_live_read_bytes": live_read_bytes,
            "delete_file_succeeded": deleted, "delete_file_error": delete_error,
            "inventory": inventory_name,
            "initial_streams": {name: {
                "type": type(stream).__name__, "encoding": getattr(stream, "encoding", None),
                "errors": getattr(stream, "errors", None),
                "raw_type": type(getattr(getattr(stream, "buffer", None), "raw", None)).__name__,
            } for name, stream in _retained.items()}}


# @beacon[
#   id=windows-output-qualification@first-file,
#   role=bootstrap: actual interpreter earliest inherited-file checkpoint,
#   slice_labels=nexus-loading-flow,mci-harness,
#   kind=ast,
#   comment=Records actual regular-file standard slots append rights same-file identity read-lifetime custody and both no-console oracles before borrowed dependencies or adoption; retains initial streams for real native and late writes without capturing or changing product handles.,
# ]
def bootstrap(lane):
    """Observe after real launch, before dependency .pth or server imports."""
    global _retained
    import atexit
    from windows_fixture_runtime import native_console_placement

    _retained = {name: getattr(sys, name) for name in ("stdout", "stderr", "__stdout__", "__stderr__")}
    row = {"pid": os.getpid(), "parent_pid": os.getppid(), "python": sys.version,
           "executable": sys.executable, "base_executable": sys._base_executable,
           "prefix": sys.prefix, "argv": sys.argv, "cwd": os.getcwd(),
           "dont_write_bytecode": sys.dont_write_bytecode,
           "server_imported": "workflowy_mcp.server" in sys.modules,
           "output_imported": "workflowy_mcp.daemon_output" in sys.modules,
           **native_console_placement(), **file_graph()}
    write_json(lane / f"output-bootstrap-{os.getpid()}.ready", row)
    await_observer(lane / f"output-bootstrap-{os.getpid()}.go")
    os.write(1, b"U02-PRE-ADOPTION-OUT\n")
    os.write(2, b"U02-PRE-ADOPTION-ERR\n")
    # Registered before OutputOwner.finalize, hence actually entered AFTER its
    # retirement. This is an atexit/native-write witness, not a DLL destructor.
    atexit.register(late_output, lane)


def service_checkpoints(lane):
    """Acknowledge observed target facts, never a requested selector/flag."""
    for path in lane.glob("output-bootstrap-*.ready"):
        go = path.with_suffix(".go")
        if go.exists():
            continue
        row = json.loads(path.read_text())
        assert row["console_oracles"]["no_console"], f"actual interpreter has a console: {path}"
        oracle = row["console_oracles"]
        assert oracle["get_console_process_list_count"] == 0 and oracle["get_console_process_list_error"] == 6
        assert not oracle["fresh_conout_opened"] and oracle["fresh_conout_error"] in (2, 6)
        assert not row["server_imported"] and not row["output_imported"]
        assert row["dont_write_bytecode"]
        channels = row["channels"]
        assert channels["stdout"]["handle"] != channels["stderr"]["handle"]
        assert channels["stdout"]["file_id_hex"] == channels["stderr"]["file_id_hex"]
        for channel in channels.values():
            assert channel["granted_access"] & 4 and not channel["granted_access"] & 2
            assert channel["path"].endswith(f"workflowy-mcp-server-{row['pid']}.log")
            assert channel["handle"] == channel["crt_handle"]
        assert row["read_lifetime_handles"], "no noninherited data-read same-file lifetime handle"
        assert not row["delete_file_succeeded"] and row["delete_file_error"] == 32
        assert {stream["raw_type"] for stream in row["initial_streams"].values()} == {"FileIO"}
        write_json(lane / f"output-bootstrap-{row['pid']}.ack.json", {
            "pid": row["pid"], "observed_checkpoint_sha256": hashlib.sha256(path.read_bytes()).hexdigest(),
            "basis": "actual inherited handles and independent native console calls", "acknowledged": True})
        go.write_text("actual file and no-console observations checked", encoding="utf-8")


def late_output(lane):
    from windows_fixture_runtime import native_console_placement
    before = native_console_placement()
    retired = _owner is not None and _owner._finalized and not _owner.file_thread.is_alive()
    write_json(lane / f"output-late-{os.getpid()}.entered.json", {
        "pid": os.getpid(), "managed_retired": retired, **before})
    data = b"U02-LATE-CRT-ROW\n" * 10000
    sys.stderr.write("U02-LATE-ADAPTER\n")
    os.write(1, data)
    _retained["stderr"].buffer.raw.write(b"U02-LATE-RETAINED\n")
    native_write(2, b"U02-LATE-STDHANDLE\n")
    write_json(lane / f"output-late-{os.getpid()}.completed.json", {
        "pid": os.getpid(), "managed_retired": retired,
        "crt_bytes": len(data), "crt_lfs": data.count(b"\n"), "crt_sha256": hashlib.sha256(data).hexdigest(),
        **native_console_placement()})


# @beacon[
#   id=windows-output-qualification@capture-boundary,
#   role=observe_install: observe the real HTTP adoption boundary,
#   slice_labels=nexus-loading-flow,mci-harness,
#   kind=ast,
#   comment=Retains a real pre-adoption StreamHandler then calls the unchanged installer once; records file adoption errors initial streams thread inventory and actual no-console facts without API interception early capture or server import.,
# ]
def observe_install(module, lane, original):
    global _owner, _retained_handler
    import logging
    import threading
    from windows_fixture_runtime import native_console_placement

    _retained_handler = logging.StreamHandler(_retained["stderr"])
    server_imported = "workflowy_mcp.server" in sys.modules
    _owner = original()
    write_json(lane / f"output-boundary-{os.getpid()}.json", {
        "pid": os.getpid(), "capture_errors": _owner.capture_errors,
        "retained_streams": {name: type(stream.buffer.raw).__name__ for name, stream in _retained.items()},
        "server_imported_at_capture": server_imported,
        "owner_module": module.__file__, "python": sys.version,
        "dont_write_bytecode": sys.dont_write_bytecode,
        "threads": [item.name for item in threading.enumerate()],
        "retired_attributes_absent": all(not hasattr(_owner, name) for name in ("readers", "_mirror")),
        **native_console_placement()})
    return _owner


def native_write(channel, data):
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.GetStdHandle.argtypes = [w.DWORD]
    kernel.GetStdHandle.restype = w.HANDLE
    kernel.WriteFile.argtypes = [w.HANDLE, ctypes.c_void_p, w.DWORD, ctypes.POINTER(w.DWORD), ctypes.c_void_p]
    kernel.WriteFile.restype = w.BOOL
    count = w.DWORD()
    if not kernel.WriteFile(kernel.GetStdHandle((-10-channel) & 0xffffffff), data, len(data), ctypes.byref(count), None):
        raise ctypes.WinError(ctypes.get_last_error())
    assert count.value == len(data)
    return {"bytes": count.value, "lf_count": data.count(b"\n"), "sha256": hashlib.sha256(data).hexdigest()}


async def large_faulthandler(lane):
    """Real GIL-held dumps into current AND retained pre-adoption stderr."""
    import asyncio
    import faulthandler
    import threading

    release = threading.Event()
    entered = [threading.Event() for _ in range(DUMP_THREADS)]
    namespace = {"release": release}
    source = "def frame_0(ready):\n    ready.set()\n    release.wait()\n"
    source += "".join(f"def frame_{index}(ready):\n    frame_{index-1}(ready)\n" for index in range(1, DUMP_DEPTH))
    # Retain the ACTUAL generated stack source before compiling/executing it.
    stack_source = lane / f"faulthandler-stack-{os.getpid()}.py.txt"
    stack_source.write_text(source, encoding="utf-8")
    exec(compile(source, str(stack_source), "exec"), namespace)
    threads = [threading.Thread(target=namespace[f"frame_{DUMP_DEPTH-1}"], args=(event,), name=f"u02-dump-{index}")
               for index, event in enumerate(entered)]
    try:
        for thread in threads:
            thread.start()
        for event in entered:
            assert await asyncio.to_thread(event.wait, 30), "dump stack fixture did not enter"
        rows = []
        for label, stream in (("ADOPTED", sys.stderr), ("RETAINED", _retained["stderr"])):
            fd = stream.fileno()
            os.write(fd, f"U02-FAULT-{label}-BEGIN\n".encode())
            before = os.fstat(fd).st_size
            # Do NOT replace this with os.write, another process, or a small dump.
            faulthandler.dump_traceback(file=stream, all_threads=True)
            size = os.fstat(fd).st_size - before
            os.write(fd, f"U02-FAULT-{label}-END\n".encode())
            assert size > MIN_DUMP_BYTES, f"real GIL-held dump was only {size} bytes"
            rows.append({"route": label, "dump_bytes": size, "threads": DUMP_THREADS,
                         "stack_depth": DUMP_DEPTH, "real_faulthandler": True, "returned": True})
        write_json(lane / f"output-faulthandler-{os.getpid()}.json", {"pid": os.getpid(), "rows": rows,
            "generated_source_sha256": hashlib.sha256(stack_source.read_bytes()).hexdigest()})
        return rows
    finally:
        release.set()
        for thread in threads:
            if thread.ident is not None:
                await asyncio.to_thread(thread.join)


# @beacon[
#   id=windows-output-qualification@producers,
#   role=configure: real native and managed producers beside WSL traffic,
#   slice_labels=nexus-loading-flow,mci-harness,
#   kind=ast,
#   comment=Registers inert producers only after the real server import; exercises retained file streams source-aware silent DEBUG decisions large real GIL-held faulthandler dumps and native progress with the managed writer paused then explicitly emits 130000 stress records without restoring routine traffic.,
# ]
def configure(server, lane):
    """Add inert test producers, not alternate production logging routes."""
    import asyncio
    import logging
    import threading
    import warnings
    from workflowy_mcp.client import api_client_core as client
    from workflowy_mcp.diagnostic_policy import output_snapshot
    from windows_fixture_runtime import native_console_placement

    @server.mcp.tool(name="d2_output_qualify")
    async def producers(records: int = 0) -> dict:
        owner = _owner
        if records:
            started = time.monotonic()
            (lane / f"output-stress-{os.getpid()}.started").write_text(str(started))
            for index in range(records):
                server.log_event(f"U02-STRESS-{index:06d}", source_id="u02.fixture.stress", template_id="u02.stress", disposition="keep")
                if index % 1000 == 0:
                    await asyncio.sleep(.001)
            await asyncio.to_thread(owner.drain)
            result = {"pid": os.getpid(), "records": records, "started": started,
                      "completed": time.monotonic(), "written_bytes": owner.written_bytes,
                      "policy": output_snapshot(), **native_console_placement()}
            write_json(lane / f"output-stress-{os.getpid()}.json", result)
            return result
        before = output_snapshot()
        server.log_event("U02-SERVER-EVENT")
        client.log_event("U02-CLIENT-EVENT", "CLIENT")
        server._log("U02-SERVER-WRAPPER")
        client._log("U02-CLIENT-WRAPPER")
        for label, cls in (("SERVER", server._ClientLogger), ("CLIENT", client._ClientLogger)):
            logger = cls(label)
            for method in ("info", "warning", "error", "debug", "exception"):
                getattr(logger, method)("U02-%s-TYPED-%s=%s", label, method, "雪")
        server.log_event("U02-SILENT-SUCCESS", source_id="u02.fixture.success", template_id="u02.success", disposition="cut")
        server.log_event("U02-MUTED-DEBUG", source_id="u02.fixture.debug", template_id="u02.debug", severity="DEBUG")
        logging.warning("U02-ROOT")
        _retained_handler.handle(logging.LogRecord("retained", logging.WARNING, "", 1, "U02-RETAINED-HANDLER", (), None))
        orphan = logging.getLogger("u02-orphan")
        orphan.propagate = False
        orphan.warning("U02-LAST-RESORT")
        logging.getLogger("uvicorn.error").error("U02-UVICORN-ERROR")
        # Synthetic provenance is UNKNOWN, so even a 200 must remain emitted.
        logging.getLogger("uvicorn.access").info('%s - "%s %s HTTP/%s" %d', "127.0.0.1", "GET", "/U02-UNKNOWN-ACCESS", "1.1", 200)
        asyncio.get_running_loop().call_exception_handler({"message": "U02-ASYNCIO"})
        tag = "U02-WARNING"
        warnings.warn(tag)
        print("U02-PYTHON-OUT")
        print("U02-PYTHON-ERR", file=sys.stderr)
        sys.__stdout__.buffer.write(b"U02-DUNDER-OUT\n")
        sys.__stderr__.write("U02-DUNDER-ERR\n")
        for name, stream in _retained.items():
            stream.buffer.raw.write(f"U02-RETAINED-{name}\n".encode())
        os.write(1, b"U02-CRT-OUT\n")
        os.write(2, b"U02-CRT-ERR\n")
        os.write(1, b"U02-INVALID:\xff\x00\xfe\n")
        native = {str(channel): native_write(channel, data) for channel, data in
                  ((1, b"U02-SLOT-OUT\n"), (2, b"U02-SLOT-ERR\n"))}
        tag = "U02-THREAD-EXCEPTION"
        def broken():
            raise RuntimeError(tag)
        thread = threading.Thread(target=broken, name="u02-producer-thread")
        thread.start()
        await asyncio.to_thread(thread.join)
        unraisable_tag = "U02-UNRAISABLE"
        class Unraisable:
            def __del__(self):
                raise RuntimeError(unraisable_tag)
        item = Unraisable()
        del item
        await asyncio.to_thread(owner.drain)
        entered, release = threading.Event(), threading.Event()
        original_write = owner._write
        def paused(fd, data):
            if data == b"U02-PAUSE-WRITER\n":
                entered.set()
                release.wait()  # Test-only pause, releases the GIL.
            return original_write(fd, data)
        owner._write = paused
        owner.submit(b"U02-PAUSE-WRITER\n")
        try:
            assert await asyncio.to_thread(entered.wait, 30)
            native_write(2, b"U02-NATIVE-WHILE-MANAGED-PAUSED\n")
            dumps = await large_faulthandler(lane)
        finally:
            release.set()
            await asyncio.to_thread(owner.drain)
            owner._write = original_write
        owner.ingress.put_nowait(object())  # Existing supervised writer fault.
        server.log_event("U02-AFTER-FILE-WORKER-FAULT")
        await asyncio.to_thread(owner.drain)
        result = {"pid": os.getpid(), "capture_errors": owner.capture_errors,
                  "file_error": owner.file_error, "path": str(owner.path),
                  "retained_file_writes": list(_retained), "native": native, "faulthandler": dumps,
                  "worker_stderr_routed": getattr(owner.file_thread, "_stderr", None) is owner.stderr_stream,
                  "retired_attributes_absent": all(not hasattr(owner, name) for name in ("readers", "_mirror")),
                  "policy_before": before, "policy_after": output_snapshot(), **native_console_placement()}
        write_json(lane / f"output-producers-{os.getpid()}.json", result)
        return result


def verify_file(lane, pid, *, records=STRESS_RECORDS):
    """Independent post-exit bytes; never derive expected counts from the file."""
    import re
    path = lane / "logs" / f"workflowy-mcp-server-{pid}.log"
    data = path.read_bytes()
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
    silent = ["U02-SILENT-SUCCESS", "U02-MUTED-DEBUG"] + [f"U02-{label}-TYPED-debug=雪" for label in ("SERVER", "CLIENT")]
    rows = []
    for marker, expected in [(marker, 1) for marker in markers] + [(marker, 0) for marker in silent]:
        encoded = marker.encode()
        count = data.count(encoded)
        assert count == expected, (marker, expected, count, path)
        lines = [line for line in data.splitlines(keepends=True) if encoded in line]
        captured = b"".join(lines)
        rows.append({"marker": marker, "expected_occurrences": expected, "actual_occurrences": count,
                     "expected_emitted_marker_bytes": len(encoded) * expected,
                     "actual_complete_line_bytes": len(captured), "physical_lfs": captured.count(b"\n"),
                     "sha256": hashlib.sha256(captured).hexdigest(), "expected_zero_bytes": expected == 0})
    indexes = [int(value) for value in re.findall(rb"U02-STRESS-(\d{6})", data)]
    assert indexes == list(range(records)), "explicit stress records lost, duplicated or reordered"
    assert data.count(b"U02-INVALID:\xff\x00\xfe\n") == 1
    assert data.count(b"daemon output file worker failure:") == 1
    assert data.count(b"U02-LATE-CRT-ROW\n") == 10000
    dumps = []
    for label in ("ADOPTED", "RETAINED"):
        begin, end = (f"U02-FAULT-{label}-{suffix}\n".encode() for suffix in ("BEGIN", "END"))
        assert data.count(begin) == data.count(end) == 1
        dump = data.split(begin)[1].split(end)[0]
        assert len(dump) > MIN_DUMP_BYTES
        assert dump.count(b"faulthandler-stack-") == DUMP_THREADS * DUMP_DEPTH
        dumps.append({"route": label, "bytes": len(dump), "lf_count": dump.count(b"\n"),
                      "sha256": hashlib.sha256(dump).hexdigest(), "expected_generated_stack_frames": DUMP_THREADS * DUMP_DEPTH})
    late = json.loads((lane / f"output-late-{pid}.completed.json").read_text())
    assert late["managed_retired"] and late["console_oracles"]["no_console"]
    result = {"pid": pid, "path": str(path), "bytes": len(data), "physical_lfs": data.count(b"\n"),
              "sha256": hashlib.sha256(data).hexdigest(), "rows": rows, "faulthandler": dumps,
              "stress_records": records, "late": late, "independent_post_exit_readback": True}
    write_json(lane / f"output-file-oracle-{pid}.json", result)
    return result
