"""One isolated RT-0 sample. No daemon or CLI entry point is invoked."""

from __future__ import annotations

import asyncio
import ast
import html
import importlib.util
import json
import os
from pathlib import Path
import re
try:
    import resource
except ImportError:  # ordinary mechanism cells may be collected on Windows
    resource = None
import sys
import time
import traceback
import types

from archive_u0.fixtures import digest, file_sha256, load_fixture
from archive_u0.rt0 import companion_hashes, write_json

PARSER_SHA = "d400359653a699b3a0fc450a537024f71bec3052f2337427ad134a005bdb2992"


class Recorder:
    def __init__(self, directory: Path):
        self.path = directory / "progress.json"
        self.data = {"status": "started", "phases": {}, "calls": [], "pid": os.getpid()}
        self.started = {}
        self.flush()

    def flush(self):
        if resource is not None:
            self.data["peak_rss_bytes"] = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss * (1 if sys.platform == "darwin" else 1024)
        write_json(self.path, self.data)

    def start(self, name):
        self.data["phases"][name] = {"status": "started"}
        self.flush()
        self.started[name] = time.perf_counter()

    def stop(self, name, *, status="complete", **facts):
        elapsed = time.perf_counter() - self.started.pop(name)
        self.data["phases"][name] = {"status": status, "elapsed_s": elapsed, **facts}
        self.flush()


def load_cut(directory: Path, parser_directory: Path):
    """Exact pinned YAML parser, no oc_view client/config import or constructor."""
    text = (parser_directory / "oc_view.py").read_text(encoding="utf-8")
    function = next(n for n in ast.parse(text).body if isinstance(n, ast.FunctionDef) and n.name == "extract_yaml_block")
    snippet = "".join(text.splitlines(keepends=True)[function.lineno - 1:function.end_lineno])
    assert digest(snippet.encode()) == PARSER_SHA
    namespace = {"re": re}
    exec(compile(snippet, "<pinned oc_view.extract_yaml_block>", "exec"), namespace)
    stub = types.ModuleType("oc_view")
    stub.extract_yaml_block = namespace["extract_yaml_block"]

    class Workflowy:
        def __init__(self, *args, **kwargs):
            raise AssertionError("RT-0 must supply its in-process wf; never construct a live client")

    stub.Workflowy = Workflowy
    sys.modules["oc_view"] = stub
    for module_name, path in (("oc_history_settings", parser_directory / "oc_history_settings.py"),
                              ("u0_selected_cut", directory / "oc_archive_cut.py")):
        spec = importlib.util.spec_from_file_location(module_name, path)
        module = importlib.util.module_from_spec(spec)
        sys.modules[module_name] = module
        spec.loader.exec_module(module)
    return module


def warm_client(directory: Path, monkeypatch, records):
    """The existing export-test lineage pattern with a full client and inert URL."""
    from pydantic import SecretStr
    from workflowy_mcp.client import WorkFlowyClient
    from workflowy_mcp.models import APIConfiguration
    from workflowy_mcp.coherence import initialize_manifest_if_absent, manifest_with_updates, new_bootstrap_manifest, write_manifest
    from workflowy_mcp.coherence.snapshot_store import new_snapshot_candidate_path, write_snapshot_candidate

    jobs, snapshots = directory / "jobs", directory / "snapshots"
    jobs.mkdir(parents=True, exist_ok=True)
    snapshots.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr("workflowy_mcp.carto_job_governance.get_cartographer_jobs_dir", lambda: jobs)
    monkeypatch.setattr("workflowy_mcp.client.api_client_core.get_runtime_subdir",
                        lambda *parts: snapshots if parts == ("nodes_export_cache",) else directory.joinpath(*parts))
    config = APIConfiguration(api_key=SecretStr("u0-inert-fixture-key"), base_url="https://fixture.invalid/api/v1")
    probe = WorkFlowyClient(config)
    paths = probe._coherence_paths()
    manifest = initialize_manifest_if_absent(paths, new_bootstrap_manifest(paths.account_root.name, now="2026-11-03T08:41:24+00:00"))
    candidate = write_snapshot_candidate(new_snapshot_candidate_path(snapshots), {"nodes": records},
        account_scope_id=paths.account_root.name, epoch_number=manifest.epoch_number, epoch_id=manifest.epoch_id,
        incorporated_through_seq=0, publication_kind="full_refresh")
    write_manifest(paths, manifest_with_updates(manifest, base_snapshot_path=candidate, coherence_mode="transition"),
                   expected_epoch_id=manifest.epoch_id, expected_head_seq=0)
    return WorkFlowyClient(config)


def wire_server(monkeypatch, client, records, vocabulary):
    from workflowy_mcp import server
    from workflowy_mcp.archive_store import ArchiveStore, set_archive_store_for_tests
    from workflowy_mcp.models import WorkFlowyNode

    by_id = {row["id"]: row for row in records}
    monkeypatch.setattr(server, "get_client", lambda: client)
    monkeypatch.setattr(server, "_rate_limiter", None)

    async def get_node(node_id, **kwargs):
        row = dict(by_id[node_id])
        client._u0_last_read_id = node_id
        row["note"] = html.escape(row.get("note") or "", quote=False)
        return WorkFlowyNode.model_validate(row)

    async def settings(target_tab):
        return list(vocabulary["note_session_tags"]), [], None, dict(vocabulary)

    def no_network(*args, **kwargs):
        raise AssertionError("no upstream/refresh/write is permitted in the RT-0 fixture")

    monkeypatch.setattr(client, "get_node", get_node)
    monkeypatch.setattr(client, "refresh_nodes_export_cache", no_network)
    monkeypatch.setattr(client, "_send_workflowy_write", no_network)
    monkeypatch.setattr(server, "_resolve_note_session_config", settings)
    set_archive_store_for_tests(ArchiveStore(folder_provider=lambda: ""))
    return server


async def dispatch(server, family, verb, params):
    from workflowy_mcp.mcp_api_registry import dispatch_operation
    registry = getattr(server, {"node": "NODE_REGISTRY", "anchor": "ANCHOR_REGISTRY", "slice_group": "SLICE_GROUP_REGISTRY",
                                "lightning_rod": "LIGHTNING_ROD_REGISTRY", "glimpse": "GLIMPSE_REGISTRY"}[family])
    return await dispatch_operation(registry, f"{family}.{verb}", params, error_logger=lambda message: None,
        operation_boundary=server._mcp_operation_boundary, mutation_admission=server._mcp_mutation_admission,
        exception_mapper=server._mcp_exception_mapper, result_finalizer=server._mcp_operation_result_finalizer,
        operation_invoker=server._mcp_archive_operation_invoker)


class InProcessWorkflowy:
    def __init__(self, server, recorder: Recorder, records):
        self.server, self.recorder = server, recorder
        self.reads = 0
        self.last = None
        self.by_id = {row["id"]: row for row in records}

    async def call(self, family, verb, params):
        phase = "peek" if family == "anchor" else "ancestors" if verb == "ancestors" else "root_note" if self.reads == 0 else "state_note"
        if verb == "read":
            self.reads += 1
        self.last = phase
        self.recorder.start(phase + "_dispatch")
        result = await dispatch(self.server, family, verb, params)
        self.recorder.stop(phase + "_dispatch")
        self.recorder.start(phase + "_serialize")
        text = result if isinstance(result, str) else json.dumps(result, ensure_ascii=False)
        self.recorder.stop(phase + "_serialize", payload_bytes=len(text.encode()))
        self.recorder.data["calls"].append({"family": family, "verb": verb, "params": params, "bytes": len(text.encode())})
        self.recorder.flush()
        return text

    async def read_note(self, handle):
        text = await self.call("node", "read", {"node_handle": handle, "max_lines": 0})
        phase = self.last
        self.recorder.start(phase + "_parse")
        try:
            data = json.loads(text)
            if isinstance(data, dict) and data.get("error"):
                raise RuntimeError(str(data["error"]))
        except json.JSONDecodeError:
            pass
        if text.startswith("⚠️⚠️⚠️ ARCHIVED NODE"):
            _, _, text = text.partition("\n")
        first, _, rest = text.partition("\n")
        self.recorder.stop(phase + "_parse")
        # The registry's read includes one blank framing line; no note rewrite.
        node_id = getattr(self.server.get_client(), "_u0_last_read_id", None)
        if node_id in self.by_id:
            assert rest == "\n" + (self.by_id[node_id].get("note") or "")
        return first, rest


async def program_sample(config, method, recorder, server, client, fixture, monkeypatch):
    root = Path(config["root"])
    assert companion_hashes(Path(config["cut_directory"])) == config["cut_hashes"]
    cut = load_cut(Path(config["cut_directory"]), root / "baseline/companion-b6a33fb/scripts")
    wf = InProcessWorkflowy(server, recorder, fixture.records)
    real_peek = server._anchor_dock_peek_impl

    async def peek(*args, **kwargs):
        recorder.start("peek_handler")
        try:
            result = await real_peek(*args, **kwargs)
        except Exception:
            recorder.stop("peek_handler", status="raised")
            raise
        recorder.stop("peek_handler", rows=len(result.get("rows", [])))
        return result

    monkeypatch.setattr(server, "_anchor_dock_peek_impl", peek)

    def parse(value):
        name = wf.last + "_parse"
        recorder.start(name)
        parsed = json.loads(value)
        recorder.stop(name)
        return parsed

    cut.json = types.SimpleNamespace(loads=parse)
    recorder.start("read_and_plan_total")
    recorder.start("read_program_total")
    try:
        root_row, parent, rows, interface, state = await cut.read_program(wf, config["program"])
    except AssertionError:
        raise  # a fixture/driver invariant failure is not an observed product raise
    except Exception as error:
        recorder.stop("read_program_total", status="raised", exception=type(error).__name__, message=str(error))
        recorder.stop("read_and_plan_total")
        return
    recorder.stop("read_program_total", rows=len(rows))
    recorder.start("plan_cut")
    try:
        plan = cut.plan_cut(root_row, rows, interface, state)
    except Exception as error:
        recorder.stop("plan_cut", status="raised", exception=type(error).__name__, message=str(error))
    else:
        recorder.stop("plan_cut")
        recorder.stop("read_and_plan_total")
        raw = json.dumps(plan, ensure_ascii=False, default=str).encode()
        (Path(config["sample_directory"]) / "plan.json").write_bytes(raw)
        eligible = [*plan.get("program", []), *plan.get("working", [])]
        recorder.data["phases"]["plan_cut"].update(plan_bytes=len(raw), plan_sha256=digest(raw),
            eligible_bytes=sum(row.get("bytes", 0) for row in eligible), kept_bytes=sum(row.get("bytes", 0) for row in plan.get("stays", [])),
            eligible_subtrees=len(eligible), kept_subtrees=len(plan.get("stays", [])))
        recorder.flush()
        return
    recorder.stop("read_and_plan_total")


async def other_sample(config, method, recorder, server, client, fixture):
    from workflowy_mcp.archive_store import ArchiveStore, set_archive_store_for_tests
    from workflowy_mcp.coherence.operation_cache import cache_operation_boundary

    directory = Path(config["sample_directory"])
    if config["kind"] == "export":
        output = directory / "exports"
        output.mkdir()
        for name, handle in (("export_session_block", "1bfde150"), ("export_mci", "[ap:Z362II]")):
            recorder.start(name)
            result = await dispatch(server, "node", "export", {"node_handle": handle, "output_file": str(output / (name + ".json"))})
            if not isinstance(result, dict) or not result.get("verified"):
                recorder.stop(name, status="raised", result=result)
            else:
                recorder.stop(name, result=result)
                recorder.data["phases"][name]["file_sha256"] = file_sha256(output / (name + ".json"))
                recorder.flush()
    else:
        root = Path(config["root"])
        store = ArchiveStore(folder_provider=lambda: str(root / "fixtures/f2"))
        set_archive_store_for_tests(store)
        async with cache_operation_boundary(client, "u0-store") as snapshot:
            recorder.start("store_cold_load")
            overlay = store.overlay_for(snapshot.view)
            recorder.stop("store_cold_load", files=len(overlay.files) if overlay else 0)
        recorder.start("first_include_read")
        result = await dispatch(server, "node", "search", method["include_query"])
        text = result if isinstance(result, str) else json.dumps(result, ensure_ascii=False)
        recorder.stop("first_include_read", payload_bytes=len(text.encode()), payload_sha256=digest(text.encode()),
                      success=not isinstance(result, dict) or result.get("success") is not False)


def main():
    config = json.loads(Path(sys.argv[1]).read_text())
    directory = Path(config["sample_directory"])
    runtime = directory / "runtime"
    runtime.mkdir()
    os.environ["WORKFLOWY_MCP_TEST_RUNTIME_DIR"] = str(runtime)
    os.environ["WORKFLOWY_MCP_TEST_ALLOW_WSL_SERVER"] = "1"
    os.environ["WORKFLOWY_MCP_TEST_DEEP_FREEZE"] = "1"
    recorder = Recorder(directory)
    try:
        method_path = Path(config["method_path"])
        assert file_sha256(method_path) == config["method_sha256"]
        method = json.loads(method_path.read_text())
        # Compare the actually imported source bytes, not just a claimed commit.
        import workflowy_mcp
        package = Path(workflowy_mcp.__file__).resolve().parent
        source = json.loads((Path(config["root"]) / "baseline/nexus-source.json").read_text())
        for relative, expected in source["source_files"].items():
            assert file_sha256(package / relative) == expected, relative
        timings = {}
        fixture = load_fixture(Path(config["root"]), "F3", timings=timings)[0]
        parts = timings[fixture.pin["path"]]
        for name, key in (("fixture_read_hash", "read_hash_s"), ("fixture_parse", "json_parse_s"), ("fixture_validation", "record_validation_s")):
            recorder.data["phases"][name] = {"status": "complete", "elapsed_s": parts[key]}
        recorder.flush()
        import pytest
        with pytest.MonkeyPatch.context() as monkeypatch:
            recorder.start("warm_start")
            client = warm_client(runtime, monkeypatch, fixture.records)
            recorder.stop("warm_start")
            server = wire_server(monkeypatch, client, fixture.records, method["vocabulary"])
            if config["kind"] == "program":
                asyncio.run(program_sample(config, method, recorder, server, client, fixture, monkeypatch))
            else:
                asyncio.run(other_sample(config, method, recorder, server, client, fixture))
            fixture.recheck()
        recorder.data["status"] = "complete"
        recorder.flush()
    except BaseException as error:
        recorder.data.update(status="harness_error", error=f"{type(error).__name__}: {error}", traceback=traceback.format_exc())
        recorder.flush()
        raise


if __name__ == "__main__":
    main()
