"""Test-only real companion adapters and exact-owned WSL process drivers.

All peer/config inputs are explicit. Imports of the unchanged companion code
are deferred until private URL, token and home roots have been established.
"""
from __future__ import annotations

import argparse
import asyncio
import hashlib
import http.client
import json
import os
from pathlib import Path
import select
import signal
import socket
import struct
import subprocess
import sys
import time
from urllib.parse import urlsplit


CLIENT_FILES = ("oc_common.py", "oc_view.py", "oc_seal.py", "workflowy_invocation.py",
                 "claude_headless/workflowy.py", "oc_client.py", "oc_mcp_silence_test.py",
                 "oc.sh", "oc_seal_status.py", "oc_history_settings.py", "test_observer_budget_real.py")
TOKEN = "d2-native-fixture-bearer"


def process_birth(pid: int) -> dict:
    proc = Path("/proc") / str(pid)
    fields = (proc / "stat").read_text().rsplit(")", 1)[1].split()
    return {"pid": pid, "start_ticks": int(fields[19]), "pgid": int(fields[2]), "state": fields[0]}


def pid_identity(pid: int) -> dict:
    """Linux birth ticks and image, never PID-only signal authority."""
    birth = process_birth(pid)
    state = birth.pop("state")
    return {**birth, "executable": None if state == "Z" else str((Path("/proc") / str(pid) / "exe").resolve())}


def write_json(path: Path, data) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(path.name + f".{os.getpid()}.tmp")
    temporary.write_text(json.dumps(data, indent=2))
    temporary.replace(path)


def record_self(scratch: Path, phase: str) -> dict:
    record = {**pid_identity(os.getpid()), "parent_pid": os.getppid(), "phase": phase,
              "lane_id": scratch.name, "before_companion_import": True}
    write_json(scratch / "wsl-process-records" / f"{record['pid']}-{record['start_ticks']}.json", record)
    return record


def process_exited(pidfd: int) -> bool:
    return bool(select.select([pidfd], [], [], 0)[0])


def signal_owned(record: dict, sig: int) -> None:
    """Open a kernel handle first, validate birth/image, then signal that handle."""
    try:
        fd = os.pidfd_open(record["pid"])
    except ProcessLookupError:
        return
    try:
        if process_exited(fd):
            return
        if pid_identity(record["pid"]) != {key: record[key] for key in ("pid", "start_ticks", "pgid", "executable")}:
            raise AssertionError("WSL fixture identity changed; not signalled")
        signal.pidfd_send_signal(fd, sig)
    finally:
        os.close(fd)


# @beacon[
#   id=windows-wsl-fixture@owned-process-cleanup,
#   role=cleanup_client_group: failed-observer WSL child closure,
#   slice_labels=nexus-loading-flow,mci-harness,
#   kind=ast,
#   comment=Keeps the un-reaped private observer as a kernel PGID anchor to discover before-ledger children then records birth/image and signals individual pidfds; never sends a process-group or pattern signal.,
# ]
def cleanup_client_group(leader: dict, scratch: Path) -> list:
    """Discover before-ledger children, then signal individually, NEVER a group.

    The parent retains the un-reaped observer/leader until this audit completes,
    so its private session/PGID cannot be reassigned to an unrelated process.
    Native Windows processes use the separate shared job/custodian owner.
    """
    anchor = process_birth(leader["pid"])
    if anchor["start_ticks"] != leader["start_ticks"] or anchor["pgid"] != leader["pid"]:
        raise AssertionError("WSL fixture lost its private, un-reaped group anchor")
    results = []
    deadline = time.monotonic() + 30
    while True:
        members = []
        for entry in Path("/proc").iterdir():
            if not entry.name.isdigit() or int(entry.name) == leader["pid"]:
                continue
            try:
                birth = process_birth(int(entry.name))
            except (FileNotFoundError, ProcessLookupError):
                continue
            if birth["pgid"] == leader["pid"]:
                if birth["state"] == "Z":
                    continue
                try:
                    record = pid_identity(int(entry.name))
                except (FileNotFoundError, ProcessLookupError):
                    continue
                try:
                    fd = os.pidfd_open(record["pid"])
                except ProcessLookupError:
                    continue
                try:
                    if process_exited(fd):
                        continue  # A zombie is already OS-exit evidence, not live work.
                finally:
                    os.close(fd)
                members.append(record)
        if not members:
            break
        for record in members:
            write_json(scratch / "wsl-kernel-owned-records" / f"{record['pid']}-{record['start_ticks']}.json", record)
            signal_owned(record, signal.SIGKILL)
            results.append({**record, "forced_test_cleanup": True})
        if time.monotonic() >= deadline:
            raise AssertionError("WSL fixture group still has children after failed-test cleanup")
        time.sleep(0.05)
    write_json(scratch / "wsl-group-cleanup.json", {"leader": leader, "individually_cleaned": results, "remaining": []})
    return results


def private_environment(url: str, home: Path) -> dict:
    parsed = urlsplit(url)
    if parsed.scheme != "http" or not parsed.hostname or parsed.port in (None, 8765, 8766):
        raise ValueError("fixture requires an explicit private plaintext port")
    env = {key: value for key, value in os.environ.items()
           if not key.startswith(("WORKFLOWY_", "OPENCODE_")) and key not in ("PYTHONPATH", "OC_SESSION_HISTORY_CONFIG",
               "OPENAI_API_KEY", "ANTHROPIC_API_KEY", "OPENROUTER_API_KEY", "GOOGLE_API_KEY", "GEMINI_API_KEY") and key.lower() not in
           ("http_proxy", "https_proxy", "all_proxy", "no_proxy")}
    home.mkdir(parents=True, exist_ok=True)
    env.update({"HOME": str(home), "WORKFLOWY_MCP_URL": url, "WORKFLOWY_BROKER_TOKEN": TOKEN,
                "NO_PROXY": parsed.hostname + ",127.0.0.1,localhost", "PYTHONDONTWRITEBYTECODE": "1",
                "OPENCODE_BASE": "http://127.0.0.1:9", "OPENCODE_PASSWORD": "fixture-never-live"})
    for key in ("XDG_CONFIG_HOME", "XDG_DATA_HOME", "XDG_STATE_HOME", "XDG_CACHE_HOME"):
        env[key] = str(home / key)
    settings = home / "history-config.json"
    write_json(settings, {"library_dir": str(home / "Library"), "export_dir": str(home / "history"),
        "originals_dir": str(home / "originals"), "archive_path": str(home / "archive.sqlite3"),
        "lock_dir": str(home / "locks"), "seals_dock": "00000000-0000-0000-0000-000000000001"})
    env["OC_SESSION_HISTORY_CONFIG"] = str(settings)
    return env


def client_manifest(companion: Path) -> dict:
    files = {name: hashlib.sha256((companion / "scripts" / name).read_bytes()).hexdigest()
             for name in CLIENT_FILES}
    commit = subprocess.check_output(["git", "-C", str(companion), "rev-parse", "HEAD"],
                                     text=True, timeout=10).strip()
    return {"commit": commit, "source_root": str(companion), "sha256": files}


def decode_call(text: str) -> dict:
    result = json.loads(text)
    if not isinstance(result, dict):
        raise AssertionError("fixture expected a structured read-only result")
    return result


# @beacon[
#   id=windows-wsl-fixture@real-adapter,
#   role=client_read: unchanged real WSL companion read/teardown entry,
#   slice_labels=nexus-loading-flow,nexus--daemon,mci-harness,
#   kind=ast,
#   comment=Drives the unchanged HTTP Seal FastMCP SDK or Claude-probe adapter against an explicitly injected private Windows peer; records process/session generation and read identity while retaining real connect/recovery/DELETE behavior.,
# ]
async def client_read(kind: str, companion: Path, *, family="system", verb="ping", params=None, phase_tag=None) -> dict:
    sys.path.insert(0, str(companion / "scripts"))
    started = time.monotonic()
    if kind == "probe":
        from claude_headless.workflowy import probe_workflowy_invocation
        value = await asyncio.to_thread(probe_workflowy_invocation, os.environ["WORKFLOWY_MCP_URL"], TOKEN)
        return {"kind": kind, "real": True, "pid": os.getpid(), "value": value,
                "duration_s": time.monotonic() - started}
    if kind == "http":
        from oc_common import WorkflowyHTTP
        client = WorkflowyHTTP()
    elif kind == "seal":
        from oc_seal import SealClient
        client = SealClient()
    elif kind in ("sdk", "fastmcp"):
        from oc_view import Workflowy
        client = Workflowy(lightweight=kind == "sdk")
    else:
        raise ValueError(kind)
    if phase_tag:
        client._headers["X-D2-Fresh-Read"] = phase_tag
    async with client:
        text = await client.call(family, verb, params or {})
        value = decode_call(text)
        capable = client._invocation_capable
        generation = client._session_generation
    return {"kind": kind, "real": True, "pid": os.getpid(), "value": value,
            "invocation_capable": capable, "session_generation": generation,
            "duration_s": time.monotonic() - started, "context_exit_completed": True}


class OwnedClient:
    """Own one fresh client process; all signals revalidate Linux birth/image."""
    def __init__(self, python: str, companion: Path, url: str, scratch: Path, kind: str, index: int):
        self.path = scratch / f"fresh-{index}.json"
        self.stdout = (scratch / f"fresh-{index}.stdout.log").open("w")
        self.stderr = (scratch / f"fresh-{index}.stderr.log").open("w")
        self.process = subprocess.Popen(
            [python, str(Path(__file__).resolve()), "--companion", str(companion), "--url", url,
             "--scratch", str(scratch), "--kind", kind, "--output", str(self.path)],
            env=private_environment(url, scratch / f"home-{index}"), stdin=subprocess.DEVNULL,
            stdout=self.stdout, stderr=self.stderr,
        )
        self.identity = pid_identity(self.process.pid)

    def close(self):
        forced = False
        try:
            if self.process.poll() is None:
                if pid_identity(self.process.pid) != self.identity:
                    raise AssertionError("WSL fixture child creation identity changed")
                self.process.send_signal(signal.SIGTERM)
                forced = True
                try:
                    self.process.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    if pid_identity(self.process.pid) == self.identity:
                        self.process.kill()
                        self.process.wait(timeout=5)
            return {**self.identity, "exit": self.process.returncode, "forced_test_cleanup": forced}
        finally:
            self.stdout.close()
            self.stderr.close()


async def mixed_batch(python: str, companion: Path, url: str, scratch: Path, *, size=32) -> dict:
    """A dozens-scale group of fresh real client processes, observed together."""
    scratch.mkdir(parents=True, exist_ok=False)
    children = []
    cleanup = []
    try:
        kinds = ("http", "seal", "sdk", "fastmcp")
        for index in range(size):
            kind = "probe" if index == 0 else kinds[index % 4]
            children.append(OwnedClient(python, companion, url, scratch, kind, index))
        codes = await asyncio.gather(*(asyncio.to_thread(child.process.wait, 60) for child in children))
        rows = []
        for child, code in zip(children, codes):
            if code:
                raise AssertionError(f"fresh real WSL adapter exited {code}: {child.path}")
            rows.append(json.loads(child.path.read_text()))
        return {"size": size, "fresh_processes": len(children), "results": rows}
    finally:
        for child in children:
            cleanup.append(child.close())
        write_json(scratch / "wsl-cleanup.json", cleanup)


def rpc_value(result: dict) -> dict:
    if isinstance(result.get("structuredContent"), dict):
        return result["structuredContent"]
    return decode_call("".join(item.get("text", "") for item in result.get("content", []) if item.get("type") == "text"))


async def fixture_metrics(companion: Path) -> dict:
    sys.path.insert(0, str(companion / "scripts"))
    from oc_common import WorkflowyHTTP
    async with WorkflowyHTTP() as client:
        return rpc_value(await client._rpc("tools/call", {"name": "d2_native_metrics", "arguments": {}}))


async def await_file(path: Path, budget=180):
    deadline = time.monotonic() + budget
    while not path.exists():
        if time.monotonic() >= deadline:
            raise AssertionError(f"WSL fixture observation budget exceeded: {path}")
        await asyncio.sleep(0.05)
    return path


async def await_running(url: str, previous_instance: str, budget=180) -> dict:
    """Already-running WSL observer: readiness and call timing share ONE clock."""
    parsed = urlsplit(url)
    deadline = time.monotonic() + budget
    while time.monotonic() < deadline:
        def probe():
            connection = http.client.HTTPConnection(parsed.hostname, parsed.port, timeout=2)
            try:
                connection.request("GET", parsed.path + "/_nexus/drain", headers={"Authorization": "Bearer " + TOKEN})
                response = connection.getresponse()
                return json.loads(response.read()) if response.status == 200 else {}
            finally:
                connection.close()
        try:
            value = await asyncio.to_thread(probe)
            if value.get("phase") == "running" and value.get("instance_id") != previous_instance:
                return {"identity": value, "wsl_monotonic": time.monotonic(), "wsl_wall": time.time()}
        except (OSError, ValueError, http.client.HTTPException):
            pass
        await asyncio.sleep(0.05)
    raise AssertionError("WSL observer did not see the new running instance")


def receipt_gap_bounds(drain_monotonic: float, reply_monotonic: float, call_duration: float) -> list:
    elapsed = reply_monotonic - drain_monotonic
    assert elapsed >= 0 and call_duration >= 0, "native QPC/call duration witness is inconsistent"
    return [elapsed, elapsed + call_duration]


def stop_owned_process(process, identity: dict, scratch: Path, phase: str) -> dict:
    """Retain a pidfd; legitimate exec enrichment keeps the same birth/PGID."""
    forced = False
    if process.poll() is None:
        current = pid_identity(process.pid)
        if (current["start_ticks"], current["pgid"]) != (identity["start_ticks"], identity["pgid"]):
            raise AssertionError("owned fixture executable changed creation identity")
        write_json(scratch / (phase + "-process.json"), {**current, "spawn_image": identity["executable"]})
        signal_owned(current, signal.SIGTERM)
        try:
            process.wait(timeout=10)
        except subprocess.TimeoutExpired:
            signal_owned(current, signal.SIGKILL)
            process.wait(timeout=5)
            forced = True
    result = {**identity, "exit": process.returncode, "forced_test_cleanup": forced}
    write_json(scratch / (phase + "-cleanup.json"), result)
    return result


# @beacon[
#   id=windows-wsl-fixture@isolated-opencode,
#   role=IsolatedOpenCode: real credential-free remote MCP catalog peer,
#   slice_labels=nexus-loading-flow,mci-harness,
#   kind=ast,
#   comment=Starts the installed headless binary on an ephemeral private port/home with no plugins or model turns; uses unchanged oc_client GETs to boot fresh location catalogs across replacement and stops only its exact owned birth/handle.,
# ]
class IsolatedOpenCode:
    def __init__(self, binary: str, companion: Path, url: str, scratch: Path):
        self.root = scratch / "opencode"
        self.root.mkdir()
        with socket.socket() as reserve:
            reserve.bind(("127.0.0.1", 0))
            port = reserve.getsockname()[1]
        assert port not in (4096, 4097, 8765, 8766, 9911)
        env = private_environment(url, self.root / "home")
        config = Path(env["XDG_CONFIG_HOME"]) / "opencode" / "opencode.json"
        write_json(config, {"mcp": {"timeout": {"catalog": 3600000, "execution": 3600000}, "servers": {
            "workflowy": {"type": "remote", "codemode": False, "oauth": False, "url": url,
                          "headers": {"Authorization": "Bearer " + TOKEN}}}}, "plugins": []})
        env["OPENCODE_PASSWORD"] = "u01-isolated-never-live"
        env["OPENCODE_BASE"] = f"http://127.0.0.1:{port}"
        # Set before oc_common can import this module and bind its base.
        os.environ["OPENCODE_BASE"] = env["OPENCODE_BASE"]
        os.environ["OPENCODE_PASSWORD"] = env["OPENCODE_PASSWORD"]
        sys.path.insert(0, str(companion / "scripts"))
        import oc_client
        self.client = oc_client
        self.log = (self.root / "serve.log").open("w")
        self.process = subprocess.Popen([binary, "serve", "--hostname", "127.0.0.1", "--port", str(port),
            "--print-logs", "--log-level", "info"], cwd=self.root, env=env,
            stdin=subprocess.DEVNULL, stdout=self.log, stderr=self.log)
        self.identity = pid_identity(self.process.pid)
        write_json(self.root / "spawn.json", {**self.identity, "port": port, "binary": binary,
            "binary_sha256": hashlib.sha256(Path(binary).read_bytes()).hexdigest(), "model_turns": 0})

    async def catalog(self, stage: str) -> dict:
        from urllib.parse import urlencode
        project = self.root / ("project-" + stage)
        project.mkdir()
        path = "/api/mcp?" + urlencode({"location[directory]": str(project)})
        deadline = time.monotonic() + 60
        attempts = []
        while time.monotonic() < deadline:
            try:
                status, rows = await asyncio.to_thread(self.client.oc_request, "GET", path, timeout=5)
                row = next((item for item in rows if item.get("name") == "workflowy"), None) if status == 200 and isinstance(rows, list) else None
                state = (row or {}).get("status") or {}
                state = state.get("status") if isinstance(state, dict) else state
                attempts.append({"http": status, "state": state})
                if state == "connected":
                    info_status, info = await asyncio.to_thread(self.client.oc_request, "GET", "/api/info", timeout=5)
                    result = {"stage": stage, "real_initialize_catalog": True, "attempts": attempts,
                              "info_http": info_status, "info": info, "fresh_location": str(project), "model_turns": 0}
                    write_json(self.root / (stage + "-catalog.json"), result)
                    return result
            except (OSError, ValueError):
                attempts.append({"http": 0, "state": "booting"})
            await asyncio.sleep(0.2)
        raise AssertionError(f"isolated real OpenCode catalog did not connect: {self.root}")

    def close(self):
        try:
            return stop_owned_process(self.process, self.identity, self.root, "opencode")
        finally:
            self.log.close()


async def seal_command(companion: Path, url: str, scratch: Path, number: int) -> dict:
    """Real CLI samples pinned to this selected observer Python, never a shared venv."""
    descriptor = json.loads((scratch / "fixture-programs.json").read_text())
    size = int(os.environ.get("NEXUS_WSL_SEAL_SWEEP_SIZE", "4"))
    selected = descriptor["programs"][:size - 2] + descriptor["programs"][-2:]
    assert 4 <= size <= len(descriptor["programs"]), "fixture sweep size must fit its explicitly prepared dataset"
    env = private_environment(url, scratch / f"seal-home-{number}")
    # oc.sh's existing launcher checks OC_PY before its shared fallback.
    # This observer already runs under the explicitly selected private Python.
    env['OC_PY'] = sys.executable
    settings_path = Path(env["OC_SESSION_HISTORY_CONFIG"])
    settings = json.loads(settings_path.read_text())
    settings["seals_dock"] = descriptor["seals_dock"]
    write_json(settings_path, settings)
    write_json(Path(settings["library_dir"]) / "app-marks" / "session-pins.json",
               {"schemaVersion": 1, "pins": {"program:" + row["core"]: {"pinned_at": 1} for row in selected}})
    out = (scratch / f"seal-{number}.stdout.json").open("w")
    err = (scratch / f"seal-{number}.stderr.log").open("w")
    actual_scan = os.environ.get("NEXUS_WSL_ACTUAL_SEAL_SCAN") == "1" and number == 0
    scanner_output = scratch / "actual-seal-scan.json"
    argv = ([sys.executable, str(Path(__file__).with_name("windows_seal_scan_qualification.py")),
             "--companion", str(companion), "--output", str(scanner_output)] if actual_scan else
            ["bash", str(companion / "scripts/oc.sh"), "seal", "--unsealed", "--json", "--under", descriptor["container"]])
    process = subprocess.Popen(argv,
                               env=env, stdin=subprocess.DEVNULL, stdout=out, stderr=err)
    identity = pid_identity(process.pid)
    write_json(scratch / f"seal-{number}-spawn.json", identity)
    try:
        code = await asyncio.to_thread(process.wait, 60)
        out.flush()
        assert code == 0, f"real seal command exited {code}: {scratch}"
        if actual_scan:
            from windows_seal_scan_qualification import verify_scan
            observation = json.loads(scanner_output.read_text())
            verify_scan(observation, size, sum(row["archived"] for row in selected))
            result = observation["result"]
        else:
            result = json.loads((scratch / f"seal-{number}.stdout.json").read_text())
        assert result["ok"] and len(result["programs"]) == size
        assert sum(row["archived"] is True for row in result["programs"]) == sum(row["archived"] for row in selected)
        assert all(row["error"] is None for row in result["programs"])
        return {"real_oc_sh_seal": True, "actual_seal_scan_run_once": actual_scan,
                "load_acceptance": False, "result": result}
    finally:
        stop_owned_process(process, identity, scratch, f"seal-{number}")
        out.close()
        err.close()


async def semantic_calls(companion: Path, scratch: Path, stage: str) -> dict:
    """Real public WSL calls; only the parser is a read-only fixture tool."""
    from windows_semantic_qualification import check_renders
    sys.path.insert(0, str(companion / 'scripts'))
    from oc_common import WorkflowyHTTP
    descriptor = json.loads((scratch / 'fixture-programs.json').read_text())['semantic']
    async with WorkflowyHTTP() as client:
        ping = decode_call(await client.call('system', 'ping', {}))
        glimpse = decode_call(await client.call('glimpse', 'run', {
            'root_handle': descriptor['ids']['root'], 'include_rows': True, 'headings_only': False}))
        dock = decode_call(await client.call('anchor', 'dock.render', {
            'dock_handle': descriptor['ids']['dock'], 'include_rows': True, 'headings_only': False}))
        parsed = rpc_value(await client._rpc('tools/call', {'name': 'd2_semantic_parse', 'arguments': {}}))
    result = {'stage': stage, 'pid': ping['pid'], 'instance_id': ping['daemon']['instance_id'],
              'glimpse': glimpse, 'dock': dock, 'parse': parsed['parse'],
              'oracle': check_renders(glimpse, dock), 'inventory': parsed['inventory'],
              'real_wsl_adapter': 'oc_common.WorkflowyHTTP', 'context_exit_completed': True}
    assert parsed['pid'] == ping['pid']
    write_json(scratch / f'semantic-wsl-{stage}.json', result)
    return result


async def observe_semantic_finalizer(url: str, scratch: Path, old: dict) -> dict:
    """Use native ASGI QPC, never subtract Windows and WSL monotonic clocks."""
    await await_file(scratch / f"semantic-finalizer-entered-{old['pid']}.json", 60)
    parsed = urlsplit(url)

    def request():
        connection = http.client.HTTPConnection(parsed.hostname, parsed.port, timeout=10)
        try:
            connection.request('GET', parsed.path + '/_nexus/drain', headers={
                'Authorization': 'Bearer ' + TOKEN, 'X-D2-Semantic-Hold': '1'})
            response = connection.getresponse()
            assert response.status == 200
            return json.loads(response.read())
        finally:
            connection.close()

    identity = await asyncio.to_thread(request)
    assert identity['pid'] == old['pid'] and identity['instance_id'] == old['instance_id']
    assert identity['phase'] == 'draining'
    assert not (scratch / 'semantic-delivery.json').exists() and not (scratch / 'job-completed').exists()
    witness = await await_file(scratch / f"semantic-held-response-{old['pid']}.json", 10)
    native = json.loads(witness.read_text())
    result = {'identity': identity, 'response_qpc': native['qpc'], 'native_response': native,
              'delivery_unavailable_while_held': True}
    write_json(scratch / 'semantic-finalizer-hold.json', result)
    (scratch / 'semantic-release-finalizer').write_text('actual old identity still draining; ordinary finalizer release')
    return result


async def observer_clients(companion: Path, handle: str):
    """Open actual old-generation HTTP/SDK sessions for later native reopen proof."""
    sys.path.insert(0, str(companion / 'scripts'))
    from oc_common import WorkflowyHTTP
    from oc_view import Workflowy
    from contextlib import AsyncExitStack
    stack = AsyncExitStack()
    try:
        peers = {kind: await stack.enter_async_context(factory()) for kind, factory in (
            ('http', WorkflowyHTTP), ('sdk', lambda: Workflowy(lightweight=True)))}
        for peer in peers.values():
            peer._fixture_before_note = await peer.read_note_text(handle)
            assert 'program_interface:' in peer._fixture_before_note, 'private live reader did not return its actual note'
        return stack, peers
    except BaseException:
        await stack.aclose()
        raise


# @beacon[
#   id=windows-wsl-fixture@retained-session-cell,
#   slice_labels=nexus-loading-flow,mci-harness,
#   kind=ast,
#   comment=Keeps 32 real legacy Python MCP sessions plus a labelled legacy GET replay through native old-process exit; records GET EOFs full accepted POST delivery and independent handle liveness beside the modern Claude cohort without closing clients to make shutdown pass.,
# ]
class IdleStreamCell:
    """Retained real SDK contexts, not short per-call sessions or reset replays."""

    def __init__(self, url: str, scratch: Path):
        self.url, self.scratch = url, scratch
        self.stack = None
        self.http = None
        self.reply = None
        self.replay_reader = None
        self.record = {"cell": "retained sessions and accepted POST tail",
                       "real_python_sessions": 32, "claude_native": False,
                       "claude_shape": "Legacy GET coverage only; modern Claude replays are recorded separately",
                       "retained_sdk_terminate_on_close": False,
                       "get_opens": 0, "get_eofs": 0, "get_errors": [],
                       "contexts_closed": False, "session_ids": []}

    async def open(self):
        from contextlib import AsyncExitStack
        import httpx
        from mcp import ClientSession
        from mcp.client.streamable_http import streamable_http_client

        self.stack = AsyncExitStack()
        owner = self

        class ObservedGet(httpx.AsyncByteStream):
            def __init__(self, stream):
                self.stream = stream

            async def __aiter__(self):
                try:
                    async for chunk in self.stream:
                        yield chunk
                except BaseException as error:
                    owner.record["get_errors"].append(type(error).__name__)
                    raise
                else:
                    owner.record["get_eofs"] += 1

            async def aclose(self):
                await self.stream.aclose()

        async def observe(response):
            session_id = response.headers.get("mcp-session-id")
            if session_id and session_id not in self.record["session_ids"]:
                self.record["session_ids"].append(session_id)
            if response.request.method == "GET" and response.status_code == 200:
                self.record["get_opens"] += 1
                response.stream = ObservedGet(response.stream)

        headers = {"Authorization": "Bearer " + TOKEN, "Accept": "application/json, text/event-stream"}
        for _ in range(self.record["real_python_sessions"]):
            http = await self.stack.enter_async_context(httpx.AsyncClient(
                headers=headers, timeout=30, trust_env=False, event_hooks={"response": [observe]}))
            # These contexts outlive the old interpreter, which destroys their
            # session table. Do not send cleanup DELETEs to its later dark port.
            # Ordinary per-call adapters elsewhere in the lane still DELETE.
            streams = await self.stack.enter_async_context(streamable_http_client(
                self.url, http_client=http, terminate_on_close=False))
            session = await self.stack.enter_async_context(ClientSession(streams[0], streams[1]))
            await session.initialize()
        assert len(self.record["session_ids"]) == self.record["real_python_sessions"]

        self.http = await self.stack.enter_async_context(httpx.AsyncClient(
            headers=headers, timeout=30, trust_env=False, event_hooks={"response": [observe]}))
        initialized = await self.http.post(self.url, json={"jsonrpc": "2.0", "id": 1, "method": "initialize",
            "params": {"protocolVersion": "2025-03-26", "capabilities": {},
                       "clientInfo": {"name": "Legacy GET coverage replay", "version": "U11 test"}}})
        initialized.raise_for_status()
        self.replay_headers = {"Mcp-Session-Id": initialized.headers["mcp-session-id"],
                               "MCP-Protocol-Version": self.decode(initialized)["result"]["protocolVersion"]}
        self.record["replay_session_id"] = self.replay_headers["Mcp-Session-Id"]
        notification = await self.http.post(self.url, headers=self.replay_headers,
            json={"jsonrpc": "2.0", "method": "notifications/initialized", "params": {}})
        notification.raise_for_status()
        stream = await self.stack.enter_async_context(self.http.stream("GET", self.url, headers=self.replay_headers))
        stream.raise_for_status()

        async def read_replay():
            async for _ in stream.aiter_bytes():
                pass
            return time.monotonic()

        self.replay_reader = asyncio.create_task(read_replay())
        self.record["before_drain"] = await self.metrics()
        self.reply = asyncio.create_task(self.http.post(self.url,
            headers={**self.replay_headers, "X-D2-Idle-Reply": "1"},
            json={"jsonrpc": "2.0", "id": 11, "method": "tools/call",
                  "params": {"name": "d2_idle_reply", "arguments": {}}}))
        await await_file(self.scratch / "idle-body-started", 10)
        self.save()

    @staticmethod
    def decode(response):
        response.raise_for_status()
        if response.headers.get("content-type", "").startswith("text/event-stream"):
            for block in response.text.replace("\r\n", "\n").split("\n\n"):
                data = "\n".join(line[5:].lstrip() for line in block.splitlines() if line.startswith("data:"))
                if data:
                    value = json.loads(data)
                    if "result" in value or "error" in value:
                        return value
            raise AssertionError("No JSON-RPC reply in the complete SSE response")
        return response.json()

    async def metrics(self):
        response = await self.http.post(self.url, headers=self.replay_headers,
            json={"jsonrpc": "2.0", "id": 12, "method": "tools/call",
                  "params": {"name": "d2_idle_metrics", "arguments": {}}})
        return rpc_value(self.decode(response)["result"])

    def save(self):
        write_json(self.scratch / "idle-cell.json", self.record)

    async def finish_old(self, modern=None):
        from windows_idle_streams import ANSWER
        reply_error = None
        try:
            response = await self.reply
            self.record["answer_bytes"] = len(response.content)
            self.record["answer_sha256"] = hashlib.sha256(response.content).hexdigest()
            (self.scratch / "idle-accepted-reply.sse").write_bytes(response.content)
            result = self.decode(response)["result"]
            assert not result.get("isError", False)
            assert rpc_value(result) == ANSWER, "accepted reply was not delivered in full"
            self.record["accepted_answer_complete"] = True
        except BaseException as error:
            self.record["accepted_answer_complete"] = False
            self.record["reply_error"] = repr(error)
            self.save()
            if modern is None:
                raise
            reply_error = error
        exit_path = self.scratch / "idle-old-exit.json"
        old = json.loads((self.scratch / "wsl-old.json").read_text(encoding="utf-8-sig"))["identity"]
        events = [json.loads(line) for line in (self.scratch / f"idle-events-{old['pid']}.jsonl").read_text().splitlines()]
        callback = next(row for row in events if row["kind"] == "post-drain callback before")
        deadline = time.monotonic() + 15  # Fixture observation only, not a product deadline.
        while not exit_path.exists():
            samples = list(self.scratch.glob("idle-old-exit.json.state-*.json"))
            if samples:
                state_path = max(samples, key=lambda path: int(path.stem.rsplit("-", 1)[1]))
                state = json.loads(state_path.read_text())
                elapsed = state["qpc"] / state["frequency"] - callback["qpc"]
                if elapsed >= 5:
                    self.record["old_process_after_target"] = state
                    self.record["callback_to_observation_s"] = elapsed
                    self.record["old_exited_before_client_cleanup"] = False
                    if modern is not None:
                        self.record["modern_at_failed_observation"] = json.loads(json.dumps(modern.record))
                    self.save()
                    raise AssertionError("old native interpreter still holds notification streams after completed drain")
            assert time.monotonic() < deadline, "independent native process observation did not arrive"
            await asyncio.sleep(0.02)
        self.record["old_exit"] = json.loads(exit_path.read_text())
        self.record["old_exited_before_client_cleanup"] = True
        self.record["contexts_open_at_old_os_exit"] = not self.record["contexts_closed"]
        assert self.replay_reader.done() and not self.replay_reader.cancelled(), "notification replay had no EOF"
        await self.replay_reader
        self.save()
        if reply_error is not None:
            raise reply_error

    async def successor(self):
        from mcp import ClientSession
        from mcp.client.streamable_http import streamable_http_client
        import httpx
        stale = await self.http.post(self.url, headers=self.replay_headers,
            json={"jsonrpc": "2.0", "id": 13, "method": "tools/list", "params": {}})
        self.record["stale_session_status"] = stale.status_code
        self.record["stale_session_body"] = stale.text
        assert stale.status_code == 404
        async def initialized(response):
            session_id = response.headers.get("mcp-session-id")
            if session_id:
                self.record["fresh_session_id"] = session_id

        async with httpx.AsyncClient(headers={"Authorization": "Bearer " + TOKEN},
                                     timeout=30, trust_env=False, event_hooks={"response": [initialized]}) as http:
            async with streamable_http_client(self.url, http_client=http) as streams:
                async with ClientSession(streams[0], streams[1]) as session:
                    await session.initialize()
                    catalog = await session.list_tools()
                    self.record["fresh_catalog"] = [tool.name for tool in catalog.tools]
        assert self.record["fresh_session_id"] not in self.record["session_ids"]
        assert "system" in self.record["fresh_catalog"]
        self.save()

    async def close(self):
        if self.reply is not None and not self.reply.done():
            (self.scratch / "idle-release-body").write_text("ordinary fixture cleanup release")
            try:
                await asyncio.wait_for(asyncio.shield(self.reply), 10)
            except (Exception, asyncio.CancelledError):
                self.reply.cancel()
                await asyncio.gather(self.reply, return_exceptions=True)
        if self.replay_reader is not None and not self.replay_reader.done():
            self.replay_reader.cancel()
        if self.replay_reader is not None:
            await asyncio.gather(self.replay_reader, return_exceptions=True)
        if self.stack is not None:
            await self.stack.aclose()
            self.stack = None
        self.record["contexts_closed"] = True
        self.save()


def verify_idle_stream_cell(scratch: Path, native: dict, result: dict) -> dict:
    """Native QPC/OS-exit and wire-content oracle, never a dark-port substitute."""
    pid = native["old"]["pid"]
    events = [json.loads(line) for line in (scratch / f"idle-events-{pid}.jsonl").read_text().splitlines()]
    by_kind = {row["kind"]: row for row in events}
    callback = by_kind["post-drain callback before"]
    after = by_kind["post-drain callback after"]
    assert callback["snapshot"]["lifecycle"]["phase"] == "exiting"
    assert callback["snapshot"]["lifecycle"]["active_work"] == 0
    assert callback["snapshot"]["lifecycle"]["active_background"] == 0
    assert callback["drained_record"]["instance_id"] == native["old"]["instance_id"]
    sessions = callback["snapshot"]["sessions"]
    retained = [row for row in sessions if row["standalone_get"]]
    assert len(retained) >= 33 and all(row["idle_deadline"] == "infinite" for row in retained)
    assert set(result["session_ids"]) <= {row["session_id"] for row in retained}
    assert callback["automatic_sse_drain"] is True and after["automatic_sse_drain"] is False
    assert by_kind["accepted wire tail held"]["qpc"] < callback["qpc"]
    assert by_kind["accepted wire tail released"]["qpc"] > after["qpc"]
    assert by_kind["accepted POST response complete"]["qpc"] > after["qpc"]
    waited = by_kind["inherited wait returned"]["snapshot"]
    assert waited["connections"] == [] and waited["asgi_tasks"] == 0
    final = by_kind["interpreter finalization"]["snapshot"]
    assert final["connections"] == [] and final["sessions"] == []
    exit_row = result["old_exit"]
    duration = exit_row["qpc"] / exit_row["frequency"] - callback["qpc"]
    assert exit_row["process_handle_observation"] and exit_row["pid"] == pid and exit_row["exit_code"] == 0
    assert 0 < duration < 5, "completed drain did not produce actual old-process exit within the test target"
    assert result["contexts_open_at_old_os_exit"] and result["accepted_answer_complete"]
    assert result["get_opens"] >= 33 and result["get_eofs"] >= 33
    assert result["stale_session_status"] == 404 and "system" in result["fresh_catalog"]
    modern = result["modern_listens"]
    assert set(modern) == {"old", "same"}
    for cohort in modern.values():
        assert cohort["size"] == 32 and cohort["actual_claude_session"] is False
        assert cohort["counts"]["acknowledgments"] == cohort["counts"]["natural_ends"] == 32
        assert cohort["counts"]["graceful_results"] == cohort["counts"]["valid_sdk_results"] == 32
        assert cohort["counts"]["eofs"] == 32 and cohort["counts"]["reader_errors"] == 0
        assert cohort["counts"]["cancelled_by_cleanup"] == 0 and not cohort["cleanup_preceded_graceful_end"]
        assert cohort["client_open_at_observed_exit"]
    assert callback["snapshot"]["modern_listens"] == 32
    assert waited["modern_listens"] == final["modern_listens"] == 0
    result["native_oracle"] = {"callback_to_os_exit_s": duration, "retained_get_count": len(retained),
        "callback_http_methods": {method: sum(row["method"] == method for row in callback["snapshot"]["connections"])
                                  for method in ("GET", "POST")},
        "old_pid": pid, "old_instance": native["old"]["instance_id"],
        "successor_pid": native["same_version"]["pid"], "successor_instance": native["same_version"]["instance_id"]}
    result["native_oracle"]["modern_listens_closed"] = 32
    result["native_oracle"]["successor_relistens_closed"] = 32
    write_json(scratch / "idle-cell-verified.json", result)
    return result


# @beacon[
#   id=windows-wsl-fixture@original-observer-read,
#   slice_labels=nexus-loading-flow,mci-harness,
#   kind=ast,
#   comment=Starts one uncapped real public read before native drain and records its full original answer and delegated send once the private upstream hold is released; successor service remains an independent observation.,
# ]
async def observe_original_read(companion: Path, scratch: Path, handle: str):
    """One real public read admitted before the cut; retain its complete original reply."""
    from test_observer_budget_real import observe_recovery
    from oc_common import WorkflowyHTTP
    from workflowy_invocation import current_observation_budget

    started = time.monotonic()
    assert current_observation_budget() is None
    async with WorkflowyHTTP() as peer:
        expected = await peer.read_note_text(handle)
        identity = decode_call(await peer.call('system', 'ping', {}))
        (scratch / 'observer-arm-original').write_text('hold only the next original private upstream read')
        observation = await observe_recovery(None, handle, None, client=peer)
    return {'started': started, 'completed': time.monotonic(), 'answer': observation['value'],
            'identity': identity, 'expected_answer': expected, 'observation': observation,
            'context_closed': peer._http.sock is None,
            'context_unbounded': current_observation_budget() is None}


async def observe_native_drain(companion: Path, scratch: Path, peers: dict, handle: str, stack):
    """Short observations close expired contexts while the original accepted read stays held."""
    from test_observer_budget_real import observe_recovery, socket_observation
    rows = await asyncio.gather(*(observe_recovery(None, handle, .35, client=peer)
                                  for peer in peers.values()))
    await stack.aclose()
    cleanup = {'http_closed': peers['http']._http.sock is None, 'sdk_closed': peers['sdk']._client is None}
    socket_result = await asyncio.to_thread(socket_observation, handle, 1.0)
    held = not (scratch / 'release-job').exists() and not (scratch / 'job-completed').exists()
    record = {'drain': dict(zip(peers, rows)), 'socket': socket_result,
              'accepted_work_still_held': held, 'drain_cleanup': cleanup}
    write_json(scratch / 'observer-drain.json', record)
    assert not (scratch / 'observer-release-original').exists()
    assert (scratch / 'observer-original-entered.json').exists()
    return record


async def observe_native_outage(url: str, scratch: Path, peers: dict, handle: str, record: dict, old_pid: int):
    """After actual finalization begins, record refusal OR silent TCP unavailability.

    Neither a port timeout nor the atexit file proves OS exit. The independent
    retained interpreter handles still own that fact. Adapter framing remains
    unbounded by the observation cap, including a connect that finishes late.
    """
    from test_observer_budget_real import observe_recovery
    from oc_common import WorkflowyHTTP
    from oc_view import Workflowy
    finalization = await await_file(scratch / f'native-final-{old_pid}.json', 60)
    parsed = urlsplit(url)
    deadline, attempts = time.monotonic() + 60, []
    while True:
        try:
            connection = await asyncio.to_thread(socket.create_connection, (parsed.hostname, parsed.port), .5)
            connection.close()
            attempts.append({'at': time.monotonic(), 'connected': True})
        except ConnectionRefusedError as error:
            witness = {'at': time.monotonic(), 'connection_refused': True, 'error': str(error),
                       'scope': 'Private port outage only; actual interpreter exit is independently retained'}
            break
        except TimeoutError as error:
            witness = {'at': time.monotonic(), 'connection_timed_out': True, 'error': str(error),
                       'scope': 'Private TCP observation timed out, not a refusal or OS-exit witness'}
            break
        assert time.monotonic() < deadline, 'private native outage was not observed'
        await asyncio.sleep(.05)
    factories = {'http-initialize': WorkflowyHTTP, 'sdk-initialize': lambda: Workflowy(lightweight=True)}
    work = [(kind, observe_recovery(factory, handle, .45)) for kind, factory in factories.items()]
    work += [(kind + '-reopen', observe_recovery(None, handle, 1.65, client=peer)) for kind, peer in peers.items()]
    record.update(outage_witness=witness, outage_probes=attempts, finalization_witness=str(finalization))
    write_json(scratch / 'observer-cut-witness.json', record)
    rows = await asyncio.gather(*(task for _, task in work), return_exceptions=True)
    record['outage'] = {kind: ({'raised': type(row).__name__, 'error': str(row)}
                              if isinstance(row, BaseException) else row) for (kind, _), row in zip(work, rows)}
    write_json(scratch / 'observer-outage.json', record)
    for row in rows:
        if isinstance(row, BaseException):
            raise row
    return record


# @beacon[
#   id=windows-wsl-fixture@sdk-completion,
#   slice_labels=nexus-loading-flow,mci-harness,
#   kind=ast,
#   comment=Retains actual old-session SDK recovery under its separate longer observer cap through complete reply new session generation exact successor identity and normal close; no in-flight timeout or late-rejection completion claim.,
# ]
async def observe_native_sdk_completion(peer, stack, handle, scratch, old_pid):
    """Distinct untouched old session; allow actual recovery to finish without framing cancellation."""
    from test_observer_budget_real import observe_recovery
    await await_file(scratch / f'native-final-{old_pid}.json', 60)
    before = peer._session_generation
    try:
        observation = await observe_recovery(None, handle, 90.0, client=peer)
        identity = decode_call(await peer.call('system', 'ping', {})) if observation['outcome'] == 'returned' else None
        after = peer._session_generation
    finally:
        await stack.aclose()
    row = {'observation': observation, 'expected_answer': peer._fixture_before_note,
           'before_generation': before, 'after_generation': after, 'identity': identity,
           'context_closed': peer._client is None,
           'scope': 'Separate 90-second observer cap; in-flight framing is not timed or cancelled'}
    write_json(scratch / 'observer-sdk-completion.json', row)
    return row


# @beacon[
#   id=windows-wsl-fixture@drain-scenario,
#   role=run_scenario: real adapters reset batches and successor WSL proof,
#   slice_labels=nexus-loading-flow,nexus--daemon,mci-harness,
#   kind=ast,
#   comment=Measures private WSL clocks reset cleanup and independent exits; selected retained sessions and accepted wire tails survive through old-process exit beside existing semantic jobs and observer cells without changing work accounting or reply framing.,
# ]
async def run_scenario(python: str, companion: Path, url: str, scratch: Path, opencode_binary: str) -> dict:
    """Retain selected semantic work, observers and GET sessions beside native exit clocks."""
    manifest = client_manifest(companion)
    # oc_common imports oc_client, whose private base/auth bind at import.
    # Establish the isolated peer before even the first cold SDK call.
    opencode = IsolatedOpenCode(opencode_binary, companion, url, scratch)
    sys.path.insert(0, str(companion / "scripts"))
    from oc_common import WorkflowyHTTP
    samples, batches, successors, catalogs, seals = [], [], [], [], []
    old = json.loads((scratch / "wsl-old.json").read_text(encoding="utf-8-sig"))
    old_instance = old["identity"]["instance_id"]
    output_qualification = (scratch / "output-qualification.json").exists()
    semantic_qualification = bool(json.loads((scratch / 'fixture-programs.json').read_text()).get('semantic')) if (scratch / 'fixture-programs.json').exists() else False
    semantic_samples, semantic_hold = [], None
    whole_work = (json.loads((scratch / 'fixture-programs.json').read_text()).get('whole_work')
                  if (scratch / 'fixture-programs.json').exists() else None)
    whole_state, whole_successors = None, []
    broker_samples = []
    broker_qualification = (scratch / 'broker-control.json').exists()
    counter_samples, output_samples = [], []
    after_faulthandler = None
    diagnostic_matrix = None
    observer_stack, observer_peers, observer_record, ordinary_observer = None, {}, None, None
    outage_stack, outage_peers = None, {}
    completion_stack, completion_task, consumers = None, None, None
    observer_handle = None
    idle_streams = None
    modern_streams = None
    modern_records = {}

    async def output_call(records=0):
        async with WorkflowyHTTP() as output_client:
            return rpc_value(await output_client._rpc("tools/call", {"name": "d2_output_qualify", "arguments": {"records": records}}))

    async def counters(stage):
        sample = await client_read("http", companion, verb="cache.counters")
        assert sample["value"]["pid"] > 0 and sample["value"]["instance_id"]
        counter_samples.append({"stage": stage, **sample})
        return sample
    raw = None
    try:
      # The native QPC starts before actual binding/compilation/file/PID/resume.
      # Persist this response even if a later catalog or workload row fails.
      cold_start = json.loads((scratch / "cold-launch-start.json").read_text(encoding="utf-8-sig"))
      cold_first = await client_read("http", companion, phase_tag="cold-first")
      cold_metrics = await fixture_metrics(companion)
      cold_sent = max(row["monotonic"] for row in cold_metrics["tagged_post_replies"] if row["tag"] == "cold-first")
      cold = {"native_start": cold_start, "first_wsl_tool_call": cold_first, "metrics": cold_metrics,
              "launch_to_first_wsl_call_s_bounds": receipt_gap_bounds(
                  cold_start["qpc"] / cold_start["frequency"], cold_sent, cold_first["duration_s"]),
              "includes_binding_file_pid_resume_startup_gc_refresh_readiness": True,
                "startup_gc_scope": ("actual installed lifespan with separately retained per-interpreter seeded startup receipts"
                    if (scratch / 'startup-evidence').exists() else
                    "actual combined installed candidate; seeded every-path matrix remains separate"
                   if (scratch / "installed-preparation.json").exists()
                   else "actual source-overlay candidate; no inferred every-path startup matrix")}
      write_json(scratch / "cold-result.json", cold)
      if broker_qualification:
          from windows_broker_qualification import exercise
          broker_samples.append(await exercise(companion, scratch, 'old', old['identity']['pid']))
      catalogs.append(await opencode.catalog("old"))
      if os.environ.get("D2_IDLE_STREAMS_QUALIFICATION"):
          idle_streams = IdleStreamCell(url, scratch)
          await idle_streams.open()
          from windows_modern_listen import ModernListenCohort
          modern_streams = ModernListenCohort(url, TOKEN)
          await modern_streams.open()
          modern_records["old"] = modern_streams.record
          write_json(scratch / "modern-listen-evidence.json", modern_records)
      if os.environ.get('D2_DIAGNOSTIC_QUALIFICATION'):
          async with WorkflowyHTTP() as diagnostic_client:
              diagnostic_matrix = rpc_value(await diagnostic_client._rpc('tools/call', {
                  'name': 'd2_diagnostic_qualify', 'arguments': {}}))
          from windows_semantic_qualification import verify_diagnostic_matrix, verify_reconcile_diagnostics
          verify_diagnostic_matrix(diagnostic_matrix['d1'])
          verify_reconcile_diagnostics(diagnostic_matrix['u07'])
          write_json(scratch / 'diagnostic-wsl.json', diagnostic_matrix)
      if semantic_qualification:
          semantic_samples.append(await semantic_calls(companion, scratch, 'old'))
      async with WorkflowyHTTP() as long_client:
        first = decode_call(await long_client.call("system", "ping", {}))
        assert first["daemon"]["instance_id"] == old_instance
        if output_qualification:
            output_samples.append(await output_call())
            after_faulthandler = await client_read("http", companion)
            assert after_faulthandler["value"]["daemon"]["instance_id"] == old_instance
            write_json(scratch / "after-faulthandler-wsl.json", after_faulthandler)
            await counters("before-load")
        parsed = urlsplit(url)
        raw = socket.create_connection((parsed.hostname, parsed.port), timeout=10)
        headers = {**long_client._headers, "Host": f"{parsed.hostname}:{parsed.port}", "Accept": "text/event-stream", "X-D2-Long-Stream": "1"}
        request = f"GET {parsed.path} HTTP/1.1\r\n" + "".join(f"{key}: {value}\r\n" for key, value in headers.items()) + "\r\n"
        raw.sendall(request.encode())
        response = b""
        while b"\r\n\r\n" not in response:
            response += raw.recv(65536)
        assert response.startswith(b"HTTP/1.1 200"), response[:40]
        try:
            samples.append(await fixture_metrics(companion))
            assert samples[0]["cache_node_count"] >= 50000, "full real-size cache was not loaded"
            for number in range(3):
                stress = asyncio.create_task(output_call(130000)) if output_qualification and number == 0 else None
                counter = asyncio.create_task(counters(f"during-load-{number}")) if output_qualification else None
                batch, seal = await asyncio.gather(mixed_batch(python, companion, url, scratch / f"batch-{number}"),
                                                   seal_command(companion, url, scratch, number))
                if stress is not None:
                    output_samples.append(await stress)
                if counter is not None:
                    await counter
                seals.append(seal)
                for row in batch["results"]:
                    if row["kind"] != "probe":
                        assert row["value"]["daemon"]["instance_id"] == old_instance
                batches.append(batch)
                await asyncio.sleep(0.5)  # Same quiescent observation point, not production GC.
                sample = await fixture_metrics(companion)
                assert sample["pending_dead_transports"] == 0
                samples.append(sample)
            natural = dict(samples[-1]["counts"])
            # Explicit WSL reset, NOT claimed to be the natural client cause.
            reset_at = time.time()
            raw.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("ii", 1, 0))
            raw.close()
            raw = None
            if long_client._http.sock is not None:
                long_client._http.sock.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("ii", 1, 0))
                long_client._http.close()
            reset_witness = await fixture_metrics(companion)
            assert reset_witness["counts"].get("long_sse_actual_detach") == 1
            assert reset_witness["counts"].get("long_sse_socket_close") == 1
            assert reset_witness["pending_dead_transports"] == 0, "reset cleanup still depends on GC"
            if whole_work:
                 from windows_whole_work import begin
                 whole_state = await begin(companion, url, scratch)
            if os.environ.get('D2_OBSERVER_QUALIFICATION'):
                from contextlib import AsyncExitStack
                from oc_view import Workflowy
                from test_observer_budget_real import NativeConsumerObservations
                descriptor = json.loads((scratch / 'fixture-programs.json').read_text())
                observer_handle = descriptor['programs'][0]['id']
                observer_stack, observer_peers = await observer_clients(companion, observer_handle)
                outage_stack, outage_peers = await observer_clients(companion, observer_handle)
                completion_stack = AsyncExitStack()
                completion_peer = await completion_stack.enter_async_context(Workflowy(lightweight=True))
                completion_peer._fixture_before_note = await completion_peer.read_note_text(observer_handle)
                consumers = NativeConsumerObservations(observer_handle).__enter__()
                # This caller budget includes the real CIM controller prelude;
                # it is not restarted when drain begins and never bounds work.
                await consumers.start(known_cap=30.0)
                ordinary_observer = asyncio.create_task(observe_original_read(
                    companion, scratch, descriptor['programs'][1]['id']))
                await await_file(scratch / 'observer-original-entered.json', 30)
            (scratch / "wsl-start-restart").write_text("reset immediately before cut")
            await await_file(scratch / "drain-observed", 30)
            if observer_peers:
                consumer_cut = time.monotonic()
                observer_record = await observe_native_drain(
                    companion, scratch, observer_peers, observer_handle, observer_stack)
                observer_stack = None
                observer_record['client_lifetimes'] = {
                    'drain': {kind: id(peer) for kind, peer in observer_peers.items()},
                    'outage': {kind: id(peer) for kind, peer in outage_peers.items()}}
                observer_record['old_identity'] = old['identity']
                maps, sockets = await asyncio.gather(consumers.finish(), asyncio.to_thread(consumers.socket_cases))
                observer_record['consumer_extensions'] = {'maps': maps, 'sockets': sockets,
                                                         'drain_observed_monotonic': consumer_cut}
                consumers.__exit__(None, None, None)
                consumers = None
                write_json(scratch / 'observer-consumer-dispositions.json', observer_record['consumer_extensions'])
                (scratch / 'observer-release-jobs').write_text('observer expiry is not terminal; release inert accepted bodies normally')
                (scratch / 'observer-release-original').write_text('observer expiry did not cancel the accepted original read')
                ordinary = await ordinary_observer
                ordinary['completed_after_expiry'] = ordinary['completed'] > max(
                    row['deadline'] for row in observer_record['drain'].values())
                observer_record['unbounded'] = ordinary
                observer_record['original_read_witness'] = json.loads((scratch / 'observer-original-released.json').read_text())
                write_json(scratch / 'observer-original-answer.json', ordinary)
            # One faithful protocol neighbor observes the typed reply without
            # call_with_recovery consuming/retrying it. Ordinary batches above
            # use the real unchanged recovery owner all the way through.
            async with WorkflowyHTTP() as during:
                typed = await during._send_tool("node", {"verb": "read", "params": {"node_handle": "00000000-0000-0000-0000-000000000000"}})
                assert "restarting" in json.dumps(typed), "new work was not typed restarting during the held drain"
            if observer_record is not None:
                observer_record['typed_drain_reply'] = typed
                observer_record['consumer_extensions']['expected_restart_id'] = json.loads(
                    typed['content'][0]['text'])['error']['restart_id']
            if whole_work:
                from windows_whole_work import finish
                whole_state = await finish(companion, scratch, whole_state, old['identity'])
            (scratch / "release-job").write_text("typed restart observed; release accepted fixture child")
            if idle_streams is not None:
                (scratch / "idle-release-body").write_text("typed restart observed; release the accepted reply body")
                await idle_streams.finish_old(modern_streams)
                await modern_streams.wait_finished()
                modern_streams.record["client_open_at_observed_exit"] = not modern_streams.record["closed"]
                write_json(scratch / "modern-listen-evidence.json", modern_records)
            if semantic_qualification:
                semantic_hold = await observe_semantic_finalizer(url, scratch, old['identity'])
            if outage_peers:
                completion_task = asyncio.create_task(observe_native_sdk_completion(
                    completion_peer, completion_stack, observer_handle, scratch, old['identity']['pid']))
                observer_record = await observe_native_outage(url, scratch, outage_peers, observer_handle, observer_record,
                                                              old['identity']['pid'])
            previous = old["identity"]
            for stage, checked in (("same", "wsl-same-checked"), ("successor", "wsl-complete")):
                observed_running = await await_running(url, previous["instance_id"])
                answer = await client_read("http", companion, phase_tag=stage)
                completed_monotonic = time.monotonic()
                call_completed_wall = time.time()
                assert completed_monotonic - observed_running["wsl_monotonic"] < 5, "cheap fresh WSL read missed the five-second test target"
                await await_file(scratch / f"wsl-{stage}.json")
                ready = json.loads((scratch / f"wsl-{stage}.json").read_text(encoding="utf-8-sig"))
                assert answer["value"]["daemon"]["instance_id"] == ready["identity"]["instance_id"]
                assert answer["value"]["daemon"]["instance_id"] != old_instance
                if stage == "same" and idle_streams is not None:
                    await idle_streams.successor()
                    # The old OS exit has already been observed with every
                    # context retained. Close stale SDK contexts while the
                    # successor can answer DELETE 404, not on a later dark
                    # Windows port where ordinary TCP setup may wait silently.
                    await idle_streams.close()
                    await modern_streams.close()
                    modern_streams = ModernListenCohort(url, TOKEN, label="Claude Code protocol replay re-listening on the successor")
                    await modern_streams.open()
                    modern_streams.record.update(daemon_pid=ready["identity"]["pid"],
                                                 daemon_instance=ready["identity"]["instance_id"])
                    modern_records["same"] = modern_streams.record
                    write_json(scratch / "modern-listen-evidence.json", modern_records)
                if stage == "successor" and modern_streams is not None:
                    await modern_streams.wait_finished()
                    modern_streams.record["client_open_at_observed_exit"] = not modern_streams.record["closed"]
                    write_json(scratch / "modern-listen-evidence.json", modern_records)
                if output_qualification:
                    counter = await counters(f"after-restart-{stage}")
                    assert counter["value"]["pid"] == ready["identity"]["pid"]
                    assert counter["value"]["instance_id"] == ready["identity"]["instance_id"]
                metrics = await fixture_metrics(companion)
                final = json.loads((scratch / f"native-final-{previous['pid']}.json").read_text())
                # Windows QPC is common across the pinned native processes.
                # Bound client receipt by reply-sent + the whole call latency;
                # never subtract Windows and WSL wall clocks (they can differ).
                sent = max(row["monotonic"] for row in metrics["tagged_post_replies"] if row["tag"] == stage)
                drain = final["drain_posts"][0]["monotonic"]
                successors.append({"stage": stage, "native_ready_observed_wall": ready["ready_observed"],
                    "wsl_running_observed": observed_running, "first_call_completed_wall": call_completed_wall,
                    "first_call_after_wsl_running_s": completed_monotonic - observed_running["wsl_monotonic"],
                    "drain_to_first_call_s_bounds": receipt_gap_bounds(drain, sent, answer["duration_s"]),
                    "answer": answer, "metrics": metrics})
                write_json(scratch / 'wsl-successor-observations.json', successors)
                if stage == 'same' and ordinary_observer is not None:
                    from test_observer_budget_real import verify_native_observers
                    observer_record['old_drain_qpc'] = final['drain_posts'][0]['monotonic']
                    observer_record['successor'] = answer['value']
                    observer_record['consumer_extensions'].update(
                        sdk_completion=await completion_task, successor=answer['value'])
                    completion_stack = None
                    verify_native_observers(observer_record)
                    write_json(scratch / 'observer-qualification.json', observer_record)
                    await outage_stack.aclose()
                    outage_stack = None
                catalogs.append(await opencode.catalog(stage))
                if broker_qualification:
                    from windows_broker_qualification import exercise
                    broker_samples.append(await exercise(companion, scratch, stage, ready['identity']['pid']))
                if semantic_qualification:
                    semantic_samples.append(await semantic_calls(companion, scratch, stage))
                if whole_work:
                    from windows_whole_work import successor
                    whole_successors.append(await successor(companion, scratch, stage, whole_state))
                previous = ready["identity"]
                (scratch / checked).write_text("fresh WSL identity checked")
        finally:
            if raw is not None:
                raw.close()
    finally:
        if whole_state is not None and whole_state.get('_observer') is not None:
            from windows_whole_work import close_semantic_jobs
            await close_semantic_jobs(scratch, whole_state)
        if consumers is not None:
            for task in consumers.tasks.values():
                if not task.done():
                    task.cancel()
            await asyncio.gather(*consumers.tasks.values(), return_exceptions=True)
            consumers.__exit__(None, None, None)
        if completion_task is not None and not completion_task.done():
            completion_task.cancel()
            await asyncio.gather(completion_task, return_exceptions=True)
        if completion_stack is not None:
            await completion_stack.aclose()
        if observer_handle is not None:
            (scratch / 'observer-release-jobs').write_text('ordinary release or failed-test cleanup; never success from cancellation')
        if observer_stack is not None:
            await observer_stack.aclose()
        if outage_stack is not None:
            await outage_stack.aclose()
        if ordinary_observer is not None and not ordinary_observer.done():
            # Failed-test cleanup only. Never acceptance credit for cancellation.
            (scratch / 'observer-release-original').write_text('failed-test cleanup release, not successful work evidence')
            ordinary_observer.cancel()
            await asyncio.gather(ordinary_observer, return_exceptions=True)
        if modern_streams is not None:
            await modern_streams.close()
            write_json(scratch / "modern-listen-evidence.json", modern_records)
        if idle_streams is not None:
            await idle_streams.close()
        opencode.close()
    after = client_manifest(companion)
    assert manifest["sha256"] == after["sha256"], "client files changed during qualification"
    return {"schema": 1, "lane": "real-wsl-adapters", "clients": manifest, "clients_after": after,
            "python": sys.version, "batches": batches, "samples": samples,
            "natural_reset_counts": natural, "deliberate_reset_at": reset_at, "deliberate_reset_witness": reset_witness,
            "natural_reset_reproduced": natural.get("wsl_nat_shutdown_winerror_10054", 0) > 0,
            "typed_draining": typed, "successors": successors,
            "real": ["WorkflowyHTTP", "SealClient", "Workflowy-SDK", "Workflowy-FastMCP", "Claude-host-probe", "isolated-OpenCode-catalog", "oc.sh-seal-four-fixture-roots"],
            "opencode_catalogs": catalogs, "seal_commands": seals,
            "output_qualification": output_samples, "counter_samples": counter_samples,
            "after_faulthandler": after_faulthandler,
             "cold": cold, "idle_streams": ({**idle_streams.record, "modern_listens": modern_records}
                                          if idle_streams is not None else None),
             'semantic_samples': semantic_samples, 'semantic_finalizer_hold': semantic_hold,
              'whole_work': whole_state, 'whole_successors': whole_successors,
               'diagnostic_matrix': diagnostic_matrix,
               'observer_qualification': observer_record,
             'broker_samples': broker_samples,
            "replay": ["raw-WSL-idle-GET/SSE-and-SO_LINGER-reset", "one-no-retry-typed-drain-observer"],
            "later_unit_acceptance": ["U04 actual SealScan and integrated D1", "U02 complete A3/exit/descendant/caller-handle/cold qualification"]}


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--companion", type=Path, required=True)
    parser.add_argument("--url", required=True)
    parser.add_argument("--scratch", type=Path, required=True)
    parser.add_argument("--kind", choices=("http", "seal", "sdk", "fastmcp", "probe"))
    parser.add_argument("--scenario", action="store_true")
    parser.add_argument("--python", default=sys.executable)
    parser.add_argument("--opencode-binary")
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    if not args.kind and not args.scenario:
        parser.error("--kind or --scenario is required")
    record_self(args.scratch, args.kind or "scenario")
    env = private_environment(args.url, args.scratch / f"home-{os.getpid()}")
    os.environ.clear()
    os.environ.update(env)
    task = run_scenario(args.python, args.companion, args.url, args.scratch, args.opencode_binary) if args.scenario else client_read(args.kind, args.companion)
    write_json(args.output, asyncio.run(task))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
