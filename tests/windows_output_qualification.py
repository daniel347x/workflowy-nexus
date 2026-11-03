"""TEST ONLY: production-entrypoint output observations, never earlier capture.

The mirror executes its real native function. A ctypes facade records the API's
actual successful character count AFTER the native call; requested bytes alone
are not attribution evidence. The external observer owns the private console.
"""
from __future__ import annotations

import ctypes
from ctypes import wintypes as w
import json
import os
from pathlib import Path
import sys
import time


def await_observer(path):
    deadline = time.monotonic() + 60
    while not path.exists():
        if time.monotonic() >= deadline:
            raise RuntimeError("test-only private console observer absent")
        time.sleep(.01)


def bootstrap(lane):
    """Pause this owned HTTP interpreter before any dependency .pth imports."""
    (lane / f"output-bootstrap-{os.getpid()}.ready").write_text("before first fixture byte")
    await_observer(lane / f"output-observer-{os.getpid()}.ready")


class ObservedFunction:
    def __init__(self, function, name, descriptor):
        object.__setattr__(self, "function", function)
        object.__setattr__(self, "name", name)
        object.__setattr__(self, "descriptor", descriptor)

    def __setattr__(self, name, value):
        setattr(self.function, name, value)

    def __call__(self, handle, buffer, requested, written, reserved):
        result = self.function(handle, buffer, requested, written, reserved)
        count = ctypes.cast(written, ctypes.POINTER(w.DWORD)).contents.value
        import threading
        record = {"function": self.name, "handle": int(handle), "requested": requested,
                  "written": count, "success": bool(result), "thread": threading.current_thread().name,
                  "accepted_hex": ctypes.string_at(buffer, count * (2 if self.name == "WriteConsoleW" else 1)).hex() if result else ""}
        os.write(self.descriptor, (json.dumps(record) + "\n").encode())
        return result


class ObservedKernel:
    def __init__(self, kernel, descriptor):
        self.kernel, self.descriptor = kernel, descriptor
        self.functions = {}

    def __getattr__(self, name):
        if name not in ("WriteConsoleW", "WriteFile"):
            return getattr(self.kernel, name)
        if name not in self.functions:
            self.functions[name] = ObservedFunction(getattr(self.kernel, name), name, self.descriptor)
        return self.functions[name]


class ObservedCtypes:
    def __init__(self, descriptor):
        self.descriptor = descriptor

    def __getattr__(self, name):
        return getattr(ctypes, name)

    def WinDLL(self, *args, **kwargs):
        kernel = ctypes.WinDLL(*args, **kwargs)
        return ObservedKernel(kernel, self.descriptor) if str(args[0]).lower() == "kernel32" else kernel


# @beacon[
#   id=windows-output-qualification@capture-boundary,
#   role=observe_install: test-only actual capture boundary observer,
#   slice_labels=nexus-loading-flow,mci-harness,
#   kind=ast,
#   comment=Records initial streams before the real HTTP capture call and actual native mirror acceptance through a ctypes facade; obsolete initial ConsoleIO objects are tested separately from post-capture retained library handlers without fixture capture or early server import.,
# ]
def observe_install(module, lane, original):
    """Observe the production call, preserving its native function and ordering."""
    retained = {name: getattr(sys, name) for name in ("stdout", "stderr", "__stdout__", "__stderr__")}
    descriptor = os.open(lane / f"mirror-{os.getpid()}.jsonl", os.O_WRONLY | os.O_CREAT | os.O_APPEND | os.O_BINARY, 0o600)
    module.ctypes = ObservedCtypes(descriptor)
    (lane / f"output-pre-capture-{os.getpid()}.ready").write_text("actual main-branch call")
    await_observer(lane / f"output-capture-{os.getpid()}.go")
    owner = original()
    observe_install.retained = retained
    observe_install.owner = owner
    (lane / f"output-boundary-{os.getpid()}.json").write_text(json.dumps({
        "pid": os.getpid(), "capture_errors": owner.capture_errors,
        "retained_streams": {name: type(getattr(getattr(stream, "buffer", None), "raw", None)).__name__ for name, stream in retained.items()},
        "server_imported_at_capture": "workflowy_mcp.server" in sys.modules,
        "owner_module": module.__file__, "python": sys.version,
        "dont_write_bytecode": sys.dont_write_bytecode,
    }))
    return owner


# @beacon[
#   id=windows-output-qualification@producers,
#   role=configure: native producer and daily-scale qualification tool,
#   slice_labels=nexus-loading-flow,mci-harness,
#   kind=ast,
#   comment=Registers private fixture-only producers after the original server import; exercises actual logging owners retained initial ConsoleIO descriptors native standard slots warnings hooks and a 130000-record file-only burst beside real WSL traffic.,
# ]
def configure(server, lane):
    """Add inert test producers, not alternate production logging routes."""
    import asyncio
    import faulthandler
    import logging
    import threading
    import warnings
    from workflowy_mcp.client import api_client_core as client

    @server.mcp.tool(name="d2_output_qualify")
    async def producers(records: int = 0) -> dict:
        owner = observe_install.owner
        if records:
            started = time.monotonic()
            (lane / f"output-stress-{os.getpid()}.started").write_text(str(started))
            for index in range(records):
                # Real server logger, explicit CLIENT policy: complete file,
                # intentionally no 130k-line display (and no console overflow).
                server.log_event(f"U02-STRESS-{index:06d}", "CLIENT")
                if index % 1000 == 0:
                    await asyncio.sleep(.001)
            await asyncio.to_thread(owner.drain)
            result = {"pid": os.getpid(), "records": records, "started": started,
                      "completed": time.monotonic(), "written_bytes": owner.written_bytes,
                      "mirror_dropped": owner._mirror.dropped}
            (lane / f"output-stress-{os.getpid()}.json").write_text(json.dumps(result))
            return result
        server.log_event("U02-SERVER-EVENT")
        client.log_event("U02-CLIENT-EVENT", "CLIENT")
        server._log("U02-SERVER-WRAPPER")
        client._log("U02-CLIENT-WRAPPER")
        for label, cls in (("SERVER", server._ClientLogger), ("CLIENT", client._ClientLogger)):
            logger = cls(label)
            for method in ("info", "warning", "error", "debug", "exception"):
                getattr(logger, method)("U02-%s-TYPED-%s=%s", label, method, "雪")
        logging.warning("U02-ROOT")
        retained_handler = logging.StreamHandler(sys.stderr)
        retained_handler.handle(logging.LogRecord("retained", logging.WARNING, "", 1, "U02-RETAINED-HANDLER", (), None))
        orphan = logging.getLogger("u02-orphan")
        orphan.propagate = False
        orphan.warning("U02-LAST-RESORT")
        logging.getLogger("uvicorn.error").error("U02-UVICORN-ERROR")
        logging.getLogger("uvicorn.access").info('%s - "%s %s HTTP/%s" %d', "127.0.0.1", "GET", "/U02-ACCESS", "1.1", 200)
        asyncio.get_running_loop().call_exception_handler({"message": "U02-ASYNCIO"})
        tag = "U02-WARNING"
        warnings.warn(tag)
        print("U02-PYTHON-OUT")
        print("U02-PYTHON-ERR", file=sys.stderr)
        sys.__stdout__.buffer.write(b"U02-DUNDER-OUT\n")
        sys.__stderr__.write("U02-DUNDER-ERR\n")
        obsolete_stream_attempts = []
        for name in ("stdout", "stderr", "__stdout__", "__stderr__"):
            stream = observe_install.retained[name]
            try:
                stream.buffer.raw.write(f"U02-OBSOLETE-{name}\n".encode())
                obsolete_stream_attempts.append({"name": name, "result": "wrote"})
            except OSError as error:
                # Deliberately retained by THIS FIXTURE, not a production
                # reference. ConsoleIO calls WriteConsoleW on the now-pipe fd,
                # which Windows rejects. Record the failed attempt explicitly;
                # it is not a captured marker or an exemption for a library.
                obsolete_stream_attempts.append({"name": name, "result": "native-write-rejected",
                                                 "error": str(error), "winerror": error.winerror})
        os.write(1, b"U02-CRT-OUT\n")
        os.write(2, b"U02-CRT-ERR\n")
        os.write(1, b"U02-INVALID:\xff\x00\xfe\n")
        kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel.GetStdHandle.argtypes = [w.DWORD]
        kernel.GetStdHandle.restype = w.HANDLE
        kernel.WriteFile.argtypes = [w.HANDLE, ctypes.c_void_p, w.DWORD, ctypes.POINTER(w.DWORD), ctypes.c_void_p]
        for channel, data in ((1, b"U02-SLOT-OUT\n"), (2, b"U02-SLOT-ERR\n")):
            count = w.DWORD()
            assert kernel.WriteFile(kernel.GetStdHandle((-10-channel) & 0xffffffff), data, len(data), ctypes.byref(count), None)
            assert count.value == len(data)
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
        sys.stderr.write("U02-FAULT-DUMP-BEGIN\n")
        faulthandler.dump_traceback(file=sys.stderr, all_threads=False)
        sys.stderr.write("U02-FAULT-DUMP-END\n")
        # Supervised internal file-worker exception, same descriptor/thread.
        owner.ingress.put_nowait(object())
        server.log_event("U02-AFTER-FILE-WORKER-FAULT")
        await asyncio.to_thread(owner.drain)
        result = {"pid": os.getpid(), "capture_errors": owner.capture_errors,
                  "file_error": owner.file_error, "path": str(owner.path),
                  "obsolete_initial_stream_attempts": obsolete_stream_attempts,
                  "worker_stderr_routed": all(getattr(t, "_stderr", None) is owner.stderr_stream for t in
                                             [owner.file_thread, owner._mirror.thread] + [r.thread for r in owner.readers])}
        (lane / f"output-producers-{os.getpid()}.json").write_text(json.dumps(result))
        return result
