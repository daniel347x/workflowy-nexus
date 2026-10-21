"""CUT-2B physical subtraction and independent preservation witnesses.

Pins are measured from 7afe1f4, never regenerated from the implementation.
Source-copy mutants are inspected, not imported or executed.
"""
from __future__ import annotations

import ast
import copy
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys

import pytest

ROOT = Path(__file__).resolve().parents[1]
PACKAGE = "src/workflowy_mcp/"
ALIASES = {
    "srv": PACKAGE + "server.py",
    "acn": PACKAGE + "client/api_client_nexus.py",
    "mgp": PACKAGE + "markdown_generate_pipeline.py",
    "cjg": PACKAGE + "carto_job_governance.py",
    "ww": PACKAGE + "weave_worker.py",
}
J_PINS = {
    "srv._handle_refresh_file_node": "8aaecc2e62c629a4d417c965b1731e48d0c977aff533bd418c4109bc913e8a58",
    "srv._start_carto_refresh_job": "6163cc48f12e314a4994f19dfa21dc3aba25ee7cf3fe924507520e505776f308",
    "srv._start_carto_bulk_visible_apply_job": "4b637d0799b5383fe21b3d9960720c7ef92a6d2dc86745371bad510f9bf81013",
    "srv._run_carto_bulk_visible_apply_job": "f98fd065744c7f380bb69a3f3298af5bbe0dde644e09e5def107c434af4ce877",
    "srv._carto_task_terminal_payload": "0afb389a1f6cde5fb7f10e09861c4d8c4e98cf3c5e2f929b57615f38c667a13b",
    "acn.WorkFlowyClientNexus.refresh_file_node_beacons": "003e3ee66aeeb2b7b1b16d3cc43062885ba54a2485d0c5f8c2c9d86c8197069c",
    "acn.WorkFlowyClientNexus.update_beacon_from_node": "07d9566c296a3e096804606db2b6c1033ecd7e91cf8ad304211d236599128814",
    "acn._apply_beacon_from_node_data": "ac81d4fe9e69efefc01fd8879f3bad63c3cd680eced8426914621553884c9f0b",
    "acn._prepare_carto_source_file": "7d23d7851d7624e676542a89e43102f45ca584291c44efc25718d466dd9a7158",
    "acn._plan_carto_file_refresh": "c1345de645adf3733e4a097942a038ce3321492f6764f1a198f9849228d7803e",
    "acn.WorkFlowyClientNexus.refresh_folder_cartographer_sync": "51ccfcd7864a73305ae8ca6f7637369230e767b40329c3a4c27c1cfff17e869b",
    "mgp._write_generated_markdown": "b3db34e382cd683ac29a2fc85597fca39ff6228c26da21e4aac8054824fe81e7",
    "mgp._run_phase8_refresh_inline": "a3bd6e0f45b42b59a5edad6bfb3529a10233f697407ea958dba0f9f7ed4db945",
    "cjg.launch_carto_refresh_job": "782e1ba0832e4417d872e35458fb6b7efe3912e30f5c7595ab1f34a42817db98",
    "srv._bulk_apply_per_file_inner_loop": "ea059d4ad7cafc37aca60001613491d29d2a1efe3e87bf1dc7c1f5ba100ee212",
    "srv.update_beacon_from_node": "0b71c7249607e6157009524f23467b8da47e0bb8873c1254904d347dacc6136f",
    "acn._detect_duplicate_source_beacon_ids": "494b3e18bb8c28c75553b5c233ba81d97a72eb0830f8f0d4aa65b7e65bedb833",
}
J_DELETED = {"ww.main", "mgp._launch_phase8_refresh_via_authority"}
J_CHANGED = "mgp.run_markdown_generate_pipeline"
J_LAUNCHER_FULL = "e1eae5325392596d22991c9fd088365ee07e4ace5b27d7cb888f40551cb083f3"


def assert_worker_absent(path):
    """Shared exact absence tripwire for the normalized S06/N06/force inventories."""
    assert not path.exists(), f"retired worker file is present: {path}"


def test_cut2b_worker_absence_tripwire_rejects_source_copy(tmp_path):
    import inspect
    path = tmp_path / "weave_worker.py"
    path.write_text("async def main():\n    pass\n", encoding="utf-8")
    source = inspect.getsource(assert_worker_absent)
    if os.environ.get("CUT2B_NEUTRALIZE_WORKER_TRIPWIRE"):
        source = source.replace("assert not path.exists()", "assert True")
    namespace = {}
    exec(source, namespace)
    with pytest.raises(AssertionError, match="retired worker file"):
        namespace["assert_worker_absent"](path)


def qualified_definitions(source):
    """Resolve definitions with enclosing class/function identity, not bare names."""
    result = {}

    def visit(node, scope=""):
        for child in ast.iter_child_nodes(node):
            if isinstance(child, (ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
                name = f"{scope}.{child.name}" if scope else child.name
                result[name] = child
                visit(child, name)
            else:
                visit(child, scope)

    visit(ast.parse(source))
    return result


def definition_record(source, qualname):
    """Use the existing J UTF-8 normalized-line hash convention."""
    node = qualified_definitions(source)[qualname]
    lines = source.splitlines(keepends=True)
    digest = lambda value: hashlib.sha256(value.encode("utf-8")).hexdigest()
    return {
        "present": True, "qualname": qualname, "range": [node.lineno, node.end_lineno],
        "body_sha256": digest("".join(lines[node.body[0].lineno - 1:node.end_lineno])),
        "sha256": digest("".join(lines[node.lineno - 1:node.end_lineno])),
        "ast_sha256": digest(ast.dump(node, include_attributes=False)),
    }


def j_sources():
    return {path: (ROOT / path).read_text(encoding="utf-8")
            for path in ALIASES.values() if (ROOT / path).exists()}


def verify_j_pins(sources):
    """These independent BASE pins cannot be weakened by editing the manifest."""
    if os.environ.get("CUT2B_NEUTRALIZE_J_PINS"):
        return  # Test-only fence sensitivity; never product source execution.
    assert len(J_PINS) == 14 + 3
    for key, expected in J_PINS.items():
        alias, qualname = key.split(".", 1)
        actual = definition_record(sources[ALIASES[alias]], qualname)
        assert actual["body_sha256"] == expected, f"J independent body pin: {key}"
        if key == "cjg.launch_carto_refresh_job":
            assert actual["sha256"] == J_LAUNCHER_FULL, f"J launcher full-definition pin: {key}"


def verify_j_register(sources, manifest):
    """Exactly two absences and CF-44, without a fourth protected exception."""
    if os.environ.get("CUT2B_NEUTRALIZE_J_REGISTER"):
        return  # Test-only fence sensitivity; never a production exception policy.
    assert len(manifest["protected"]) == 17
    assert ALIASES["ww"] not in sources, "retired worker file is present"
    pipeline = qualified_definitions(sources[ALIASES["mgp"]])
    assert "_launch_phase8_refresh_via_authority" not in pipeline, "retired phase8 launcher is present"
    for row in manifest["protected"]:
        key, current = row["key"], row["versions"]["merged"]
        if key in J_DELETED:
            assert current == {"present": False}, key
            continue
        assert current["present"], key
        actual = definition_record(sources[row["file"]], current["qualname"])
        for field in ("qualname", "range", "body_sha256", "sha256", "ast_sha256"):
            assert current[field] == actual[field], (key, field)
        if key == J_CHANGED:
            assert current["body_sha256"] != row["versions"]["main"]["body_sha256"], key
        else:
            assert current["body_sha256"] == row["versions"]["main"]["body_sha256"], f"fourth J exception: {key}"
    assert {key for key in manifest["named_dispositions"] if key.startswith("cut2b:")} == {
        "cut2b:" + key for key in J_DELETED | {J_CHANGED}
    }, "fourth J disposition"


@pytest.mark.asyncio
async def test_unpopulated_sentinel_moves_without_adoption_import(tmp_path, monkeypatch):
    """The real fresh client refuses capture until local publication; imports stay cache-only."""
    from pydantic import SecretStr
    from workflowy_mcp import carto_job_governance as governance
    from workflowy_mcp.client import api_client_core as core
    from workflowy_mcp.coherence import cache_view
    from workflowy_mcp.coherence.errors import CoherenceStateMissingError
    from workflowy_mcp.coherence.operation_cache import capture_operation_cache
    from workflowy_mcp.models import APIConfiguration

    monkeypatch.setattr(governance, "get_cartographer_jobs_dir", lambda: tmp_path / "jobs")
    monkeypatch.setattr(core, "get_runtime_subdir", lambda *parts: tmp_path.joinpath(*parts))
    if os.environ.get("CUT2B_NEUTRALIZE_SENTINEL_MOVE"):
        monkeypatch.setattr(cache_view, "UNPOPULATED_EPOCH_ID", "f" * 32)
    client = core.WorkFlowyClientCore(APIConfiguration(
        api_key=SecretStr("cut2b-isolated-fixture"), base_url="https://cut2b.invalid/api/v1"))
    view = client._cache_view_publisher.capture()
    assert (view.epoch_number, view.epoch_id, view.adopted_sequence) == (0, "0" * 32, 0)
    assert view.nodes_export == {"nodes": []} and view.account_scope_id == client._safe_account_scope_id()
    assert cache_view.is_unpopulated_view(view)
    with pytest.raises(CoherenceStateMissingError, match="cache refresh"):
        await capture_operation_cache(client, "cut2b-empty")
    published = client._publish_lineage_view(
        {"nodes": [{"id": "cut2b", "name": "populated"}]}, epoch_number=1,
        epoch_id="e" * 32, adopted_sequence=0, snapshot_timestamp=None)
    assert (await capture_operation_cache(client, "cut2b-populated")).view is published
    assert not (ROOT / PACKAGE / "coherence/adoption.py").exists()
    tree = ast.parse((ROOT / PACKAGE / "coherence/cache_view.py").read_text())
    for name in ("unpopulated_cache_view", "is_unpopulated_view"):
        assert len([node for node in ast.walk(tree) if isinstance(node, ast.FunctionDef) and node.name == name]) == 1
    assert len([node for node in ast.walk(tree) if isinstance(node, ast.Name) and
                isinstance(node.ctx, ast.Store) and node.id == "UNPOPULATED_EPOCH_ID"]) == 1
    environment = os.environ.copy()
    for key in ("WORKFLOWY_API_KEY", "WORKFLOWY_NEXUS_CONFIG", "WORKFLOWY_BROKER_TOKEN_FILE",
                "WORKFLOWY_MCP_BEARER", "WORKFLOWY_MCP_HTTP_DIAL_HOST"):
        environment.pop(key, None)
    environment["PYTHONPATH"] = str(ROOT / "src")
    script = "import sys; import workflowy_mcp.coherence; assert 'workflowy_mcp.server' not in sys.modules; assert 'workflowy_mcp.coherence.adoption' not in sys.modules"
    child = subprocess.run([sys.executable, "-c", script], cwd=ROOT, env=environment,
                           capture_output=True, text=True, timeout=30)
    assert child.returncode == 0, child.stderr


def test_cut2b_j_unchanged_bodies_and_seams():
    verify_j_pins(j_sources())


@pytest.mark.parametrize("key", tuple(J_PINS))
def test_cut2b_j_fence_rejects_untouched_body_and_seam_mutations(key):
    sources = j_sources()
    manifest = json.loads((ROOT / "tests/beacon_robustness_u09_manifest.json").read_text())
    alias, qualname = key.split(".", 1)
    path = ALIASES[alias]
    source = sources[path]
    node = qualified_definitions(source)[qualname]
    lines = source.splitlines(keepends=True)
    indent = " " * node.body[0].col_offset
    lines.insert(node.body[0].lineno - 1, indent + "pass  # cut2b body mutant\n")
    sources[path] = "".join(lines)
    for row in manifest["protected"]:
        if row["file"] == path and row["versions"]["merged"].get("qualname") == qualname:
            row["versions"]["merged"].update(definition_record(sources[path], qualname))
    with pytest.raises(AssertionError, match=key.replace(".", r"\.")):
        verify_j_pins(sources)


@pytest.mark.parametrize("mutant", ["fourth_exception", "fourth_body", "worker", "phase8"])
def test_cut2b_j_register_rejects_extra_exception_and_retired_definition(mutant):
    sources = j_sources()
    manifest = copy.deepcopy(json.loads((ROOT / "tests/beacon_robustness_u09_manifest.json").read_text()))
    if mutant == "worker":
        sources[ALIASES["ww"]] = "async def main():\n    pass\n"
        expected = "retired worker file"
    elif mutant == "phase8":
        sources[ALIASES["mgp"]] += "\nasync def _launch_phase8_refresh_via_authority():\n    pass\n"
        expected = "retired phase8 launcher"
    elif mutant == "fourth_body":
        row = next(row for row in manifest["protected"] if row["key"] == "srv._handle_refresh_file_node")
        path, qualified = row["file"], row["versions"]["merged"]["qualname"]
        node = qualified_definitions(sources[path])[qualified]
        lines = sources[path].splitlines(keepends=True)
        lines.insert(node.body[0].lineno - 1, " " * node.body[0].col_offset + "pass\n")
        sources[path] = "".join(lines)
        row["versions"]["merged"].update(definition_record(sources[path], qualified))
        expected = "fourth J exception"
    else:
        manifest["named_dispositions"]["cut2b:srv._handle_refresh_file_node"] = "unauthorized fourth exception"
        expected = "fourth J disposition"
    with pytest.raises(AssertionError, match=expected):
        verify_j_register(sources, manifest)
