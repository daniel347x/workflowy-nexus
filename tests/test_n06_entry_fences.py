"""T02/E4 and N06a's T11 share: alias-aware startup/path ownership fences.

This is deliberately a small, closed startup surface, not a Python security
analyzer. Imports, simple callable aliases, path-producing wrappers and writer
path assignments are followed. Unknown full-transport run receivers fail the
closed entry census instead of being assumed guarded.
"""

from __future__ import annotations

import ast
import os
import re
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
PACKAGE = ROOT / "src" / "workflowy_mcp"
MODULES = {
    "workflowy_mcp.server_bootstrap": "server_bootstrap.py",
    "workflowy_mcp.coherence.paths": "coherence/paths.py",
    "workflowy_mcp.__main__": "__main__.py",
    "workflowy_mcp.server": "server.py",
    "workflowy_mcp.daemon": "daemon.py",
    "workflowy_mcp.broker": "broker.py",
    "workflowy_mcp.shim": "shim.py",
    "workflowy_mcp.weave_worker": "weave_worker.py",
    "workflowy_mcp.client.api_client_core": "client/api_client_core.py",
}
GUARD = "workflowy_mcp.server_bootstrap.acquire_single_writer_guard"


def sources() -> dict[str, str]:
    return {module: (PACKAGE / path).read_text(encoding="utf-8") for module, path in MODULES.items()}


def dotted(node: ast.AST) -> str:
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        return dotted(node.value) + "." + node.attr
    return "<dynamic>"


def imports(tree: ast.Module, module: str) -> dict[str, str]:
    aliases = {}
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for item in node.names:
                aliases[item.asname or item.name.split(".")[0]] = item.name if item.asname else item.name.split(".")[0]
        elif isinstance(node, ast.ImportFrom):
            package = module.rsplit(".", 1)[0]
            if node.level:
                package = ".".join(package.split(".")[:len(package.split(".")) - node.level + 1])
                prefix = package + ("." + node.module if node.module else "")
            else:
                prefix = node.module or ""
            for item in node.names:
                aliases[item.asname or item.name] = prefix + "." + item.name
    # Fixed point for simple aliases, including aliased imported callables.
    for _ in range(4):
        for node in ast.walk(tree):
            if isinstance(node, ast.Assign):
                value = resolve(node.value, aliases)
                if value != "<dynamic>":
                    for target in node.targets:
                        if isinstance(target, ast.Name) and target.id != value:
                            aliases.setdefault(target.id, value)
    return aliases


def resolve(node: ast.AST, aliases: dict[str, str]) -> str:
    value = dotted(node)
    head, *tail = value.split(".")
    return ".".join([aliases.get(head, head), *tail])


def definitions(tree: ast.Module, module: str):
    """Each call keeps its owning function, not merely a matching source string."""
    def walk(node, owner):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            owner = owner + "." + node.name
        yield node, owner
        for child in ast.iter_child_nodes(node):
            yield from walk(child, owner)
    return list(walk(tree, module))


def function(tree: ast.Module, name: str):
    return next(node for node in tree.body if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name == name)


def assert_entry_fences(texts: dict[str, str]) -> None:
    trees = {module: ast.parse(text) for module, text in texts.items()}
    acquisitions = []
    guard_edges = []
    definitions_by_module = {}
    for module, tree in trees.items():
        aliases = imports(tree, module)
        owned = definitions(tree, module)
        definitions_by_module[module] = owned
        tainted = set()
        producers = {"workflowy_mcp.coherence.paths.writer_lock_path"}
        def writer(node):
            if isinstance(node, ast.Name) and node.id in tainted:
                return True
            if isinstance(node, ast.Attribute) and node.attr == "writer_lock_path":
                return True
            if isinstance(node, ast.Call) and resolve(node.func, aliases) in producers:
                return True
            return any(writer(child) for child in ast.iter_child_nodes(node))
        for _ in range(4):
            for node, owner in owned:
                if isinstance(node, ast.Assign) and writer(node.value):
                    tainted.update(target.id for target in node.targets if isinstance(target, ast.Name))
                if isinstance(node, ast.Return) and node.value is not None and writer(node.value):
                    producers.add(owner)
                    producers.add(owner.rsplit(".", 1)[-1])
        for node, owner in owned:
            if not isinstance(node, ast.Call):
                continue
            callee = resolve(node.func, aliases)
            if callee == GUARD:
                guard_edges.append(owner)
            if callee.rsplit(".", 1)[-1] in ("acquire_os_lock", "acquire_os_lock_async", "os_lock", "async_os_lock"):
                args = [*node.args, *(kw.value for kw in node.keywords)]
                if any(writer(arg) for arg in args):
                    acquisitions.append(owner)
                    assert owner == GUARD, f"foreign writer acquisition: {owner} -> {callee}"
                    assert {kw.arg: ast.literal_eval(kw.value) for kw in node.keywords} == {"timeout_seconds": 0}
            # This is a maintained, enumerated app surface. A new/aliased app
            # run is not silently presumed to use server.lifespan.
            if isinstance(node.func, ast.Attribute) and node.func.attr == "run" and any(
                kw.arg == "transport" and isinstance(kw.value, ast.Constant) and kw.value.value in ("http", "stdio")
                for kw in node.keywords
            ):
                if module == "workflowy_mcp.shim":
                    assert dotted(node.func.value) == "proxy"
                else:
                    assert owner in ("workflowy_mcp.__main__.main", "workflowy_mcp.daemon.run_http_daemon", "workflowy_mcp.server"), f"alternate full entry: {owner}"
                    assert dotted(node.func.value) == "mcp", f"unknown full app receiver: {dotted(node.func.value)}"
            # Follow aliases for release too; accepting a renamed release would
            # make a retained global merely decorative.
            if module == "workflowy_mcp.server_bootstrap" or owner == "workflowy_mcp.server.lifespan":
                terminal = callee.rsplit(".", 1)[-1]
                assert callee == "platform.release" or terminal not in ("release", "_unlock_handle", "os_lock", "async_os_lock"), f"early writer release/context manager: {callee}"
                assert terminal not in ("kill", "terminate", "sleep", "Popen"), f"guard protocol/kill: {callee}"
                assert not (terminal == "close" and ".handle." in callee), f"early handle close: {callee}"
    assert acquisitions == [GUARD], acquisitions
    assert guard_edges == ["workflowy_mcp.server.lifespan"], f"guard outside shared lifespan: {guard_edges}"

    bootstrap = trees["workflowy_mcp.server_bootstrap"]
    guard = function(bootstrap, "acquire_single_writer_guard")
    assert not any(isinstance(node, ast.Attribute) and node.attr in ("environ", "getenv") for node in ast.walk(guard)), "guard override"
    assert any(isinstance(node, ast.Global) and "_writer_guard" in node.names for node in guard.body)
    assert any(isinstance(node, ast.Call) and dotted(node.func) == "os.set_inheritable" and isinstance(node.args[-1], ast.Constant) and node.args[-1].value is False for node in ast.walk(guard))
    assignments = [node for node in ast.walk(guard) if isinstance(node, ast.Assign) and any(isinstance(t, ast.Name) and t.id == "_writer_guard" for t in node.targets)]
    assert len(assignments) == 1 and isinstance(assignments[0].value, ast.Call), "guard retention reset"
    assert dotted(assignments[0].value.func) == "gov.acquire_os_lock"

    server = trees["workflowy_mcp.server"]
    lifespan = function(server, "lifespan")
    body = [node for node in lifespan.body if not isinstance(node, (ast.Global, ast.Expr)) or not isinstance(getattr(node, "value", None), ast.Constant)]
    calls = [node for node in ast.walk(lifespan) if isinstance(node, ast.Call)]
    first = next(node for node in body if not isinstance(node, ast.Global))
    assert isinstance(first, ast.Expr) and dotted(first.value.func) == "server_bootstrap.refuse_wsl_server", "lifespan refusal first"
    line = {dotted(call.func): call.lineno for call in calls}
    assert line["get_server_config"] < line["server_bootstrap.acquire_single_writer_guard"] < line["WorkFlowyClient"] < line["_sweep_carto_governance"]
    assert sum(dotted(call.func) == "get_server_config" for call in calls) == 1
    app = next(node.value for node in server.body if isinstance(node, ast.Assign) and any(isinstance(t, ast.Name) and t.id == "mcp" for t in node.targets))
    assert any(kw.arg == "lifespan" and dotted(kw.value) == "lifespan" for kw in app.keywords), "unguarded app registration"
    direct = server.body[-1]
    assert isinstance(direct, ast.If)
    assert dotted(direct.body[0].value.func) == "server_bootstrap.refuse_wsl_server", "direct refusal after diagnostics"

    main = function(trees["workflowy_mcp.__main__"], "main")
    refusal = next(node.lineno for node in ast.walk(main) if isinstance(node, ast.Call) and dotted(node.func) == "refuse_wsl_server")
    server_import = next(node.lineno for node in ast.walk(main) if isinstance(node, ast.ImportFrom) and node.module == "workflowy_mcp.server")
    assert refusal < server_import
    broker = function(trees["workflowy_mcp.broker"], "run_broker")
    calls = [node for node in ast.walk(broker) if isinstance(node, ast.Call)]
    refusal = next(node.lineno for node in calls if dotted(node.func) == "refuse_wsl_server")
    assert all(refusal < node.lineno for node in calls if dotted(node.func) in ("get_or_create_token", "ensure_log_dir", "websockets.serve", "_log"))

    paths = trees["workflowy_mcp.coherence.paths"]
    filenames = [(module, node) for module, tree in trees.items() for node in ast.walk(tree) if isinstance(node, ast.Constant) and node.value == "writer.lock"]
    assert len(filenames) == 1 and filenames[0][0] == "workflowy_mcp.coherence.paths"
    assert sum(isinstance(node, ast.FunctionDef) and node.name == "writer_lock_path" for node in ast.walk(paths)) == 1


def injected(texts: dict[str, str], fault: str) -> dict[str, str]:
    changed = dict(texts)
    main = "workflowy_mcp.__main__"
    if fault == "alternate_stdio":
        changed[main] += '\nfrom fastmcp import FastMCP as Alternate\nAlternate("unguarded").run(transport="stdio")\n'
    elif fault == "foreign_lock":
        changed[main] += '\nfrom .coherence.paths import writer_lock_path\nfrom . import carto_job_governance as gov\ndef illegal(scope):\n    path = writer_lock_path(scope)\n    gov.acquire_os_lock(path, timeout_seconds=0)\n'
    elif fault == "alias_bypass":
        changed[main] += '\nfrom .coherence.paths import writer_lock_path as destination\nfrom .carto_job_governance import acquire_os_lock as renamed\ndef hidden(scope):\n    elsewhere = destination(scope)\n    alias = renamed\n    alias(elsewhere, timeout_seconds=0)\n'
    elif fault == "early_release":
        key = "workflowy_mcp.server_bootstrap"
        changed[key] = changed[key].replace('        return _writer_guard\n', '        _writer_guard.release()\n        return _writer_guard\n')
    else:
        raise AssertionError(f"unknown fixture fault {fault}")
    return changed


def test_production_entry_fence():
    text = sources()
    mutation = os.environ.get("N06_TEST_MUTATION", "")
    if mutation.startswith("fence_"):
        text = injected(text, mutation.removeprefix("fence_"))
    assert_entry_fences(text)


@pytest.mark.parametrize("fault", ["alternate_stdio", "foreign_lock", "alias_bypass", "early_release"])
def test_fence_rejects_production_shaped_aliases_and_bypasses(fault):
    with pytest.raises(AssertionError):
        assert_entry_fences(injected(sources(), fault))


def test_scripts_and_guard_environment_contract():
    pyproject = (ROOT / "pyproject.toml").read_text(encoding="utf-8")
    for script, target in (("workflowy-mcp", "workflowy_mcp.__main__:main"), ("workflowy-mcp-shim", "workflowy_mcp.shim:main"), ("workflowy-glimpse-broker", "workflowy_mcp.broker:main")):
        assert re.search(rf'^{re.escape(script)}\s*=\s*"{re.escape(target)}"', pyproject, re.M)
    daemon = ast.parse((PACKAGE / "daemon.py").read_text(encoding="utf-8"))
    resolver = function(daemon, "resolve_transport")
    assert any(isinstance(node, ast.Constant) and node.value == "stdio" for node in ast.walk(resolver))
    bootstrap = (PACKAGE / "server_bootstrap.py").read_text(encoding="utf-8")
    envs = set(re.findall(r'WORKFLOWY_[A-Z0-9_]+', bootstrap))
    assert envs == {"WORKFLOWY_MCP_TEST_ALLOW_WSL_SERVER"}
    conftest = (ROOT / "tests" / "conftest.py").read_text(encoding="utf-8")
    assert 'os.environ["WORKFLOWY_MCP_TEST_ALLOW_WSL_SERVER"] = "1"' in conftest
    assert 'os.environ.pop("WORKFLOWY_MCP_TEST_ALLOW_WSL_SERVER", None)' in conftest


def test_documentation_describes_only_delivered_n06a():
    readme = (ROOT / "README.md").read_text(encoding="utf-8")
    config = (ROOT / "CONFIG_REFERENCE.md").read_text(encoding="utf-8")
    assert "<jobs_root>/.coherence/<32-hex account>/writer.lock" in readme
    assert "FATAL: another Workflowy full server already holds '{lock_path}'." in readme
    assert "FATAL: cannot acquire the Workflowy writer guard at '{lock_path}' ({exception_type})." in readme
    assert "Native Linux" in readme and "from a WSL shell" in readme
    assert "No upgrade handshake is delivered" in readme
    assert "WORKFLOWY_MCP_TEST_ALLOW_WSL_SERVER=1" in config
    assert "exact value `1`" in config and "never the writer guard" in config
    assert "whole account coherence artifact set" in config
    assert "WORKFLOWY_MCP_DAEMON_DRAIN_TIMEOUT_S" not in config


def test_direct_module_authorized_hunk_preserves_all_existing_diagnostics():
    tree = ast.parse((PACKAGE / "server.py").read_text(encoding="utf-8"))
    direct = tree.body[-1]
    text = ast.unparse(direct)
    assert text.index("refuse_wsl_server") < text.index("root = logging.getLogger")
    assert 'mcp.run(transport=\'stdio\')' in text
    for diagnostic in ("NUCLEAR LOGGING ACTIVE", "STDERR TEST", "Standard Output Redirection Test"):
        assert diagnostic in text
