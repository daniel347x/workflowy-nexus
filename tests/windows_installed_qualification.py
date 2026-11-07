"""Test-only wheel, installed-byte and dependency evidence; never a product loader."""
from __future__ import annotations

import ast
import hashlib
import importlib.metadata
import importlib.util
import json
from pathlib import Path, PurePosixPath, PureWindowsPath
import sys
import zipfile

ROOT_MODULES = (
    "nexus_map_codebase", "beacon_obtain_code_snippet", "markdown_roundtrip",
    "glimpse_deploy_trampoline", "beacon_mutation_contract", "beacon_source",
    "beacon_edits", "beacon_findings", "beacon_resolutions",
)


def digest(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def wheel_manifest(wheel: Path, source: Path, commit: str, tree: str) -> dict:
    """Require the genuine clean build stamp and every shipped Python source byte."""
    with zipfile.ZipFile(wheel) as archive:
        members = {name: archive.read(name) for name in archive.namelist() if not name.endswith("/")}
    stamp = {}
    for statement in ast.parse(members["workflowy_mcp/_build_identity.py"].decode()).body:
        if isinstance(statement, ast.Assign):
            stamp[statement.targets[0].id] = ast.literal_eval(statement.value)
    assert stamp["SOURCE_COMMIT"] == commit and stamp["SOURCE_IDENTITY_KIND"] == "git", "wheel source identity"
    expected = {"workflowy_mcp/" + path.relative_to(source / "src/workflowy_mcp").as_posix(): path
                for path in (source / "src/workflowy_mcp").rglob("*.py")}
    expected.update({name + ".py": source / (name + ".py") for name in ROOT_MODULES})
    for name, path in expected.items():
        assert members[name] == path.read_bytes(), f"wheel/source mismatch: {name}"
    assert {name for name in members if name.endswith(".py")} == set(expected) | {"workflowy_mcp/_build_identity.py"}
    return {"schema": 1, "commit": commit, "source_tree": tree, "wheel": str(wheel),
            "wheel_sha256": digest(wheel.read_bytes()), "stamp": stamp,
            "product": {name: digest(data) for name, data in members.items() if name.endswith(".py")},
            "members": {name: {"bytes": len(data), "sha256": digest(data)} for name, data in members.items()}}


def verify_installed(record: dict, manifest: dict) -> None:
    """Reject overlays, borrowed sites, incomplete parity and counterfeit shim identity."""
    assert record["commit"] == manifest["commit"] and record["identity_kind"] == "git", "installed identity"
    assert record["product"] == manifest["product"], "installed product bytes"
    # A saved Windows inventory is also verified from the WSL runner. Never
    # reinterpret its drive/backslashes as a relative POSIX filename.
    path_type = PureWindowsPath if len(record["prefix"]) > 1 and record["prefix"][1] == ":" else PurePosixPath
    prefix = path_type(record["prefix"])
    site = prefix / "Lib/site-packages"
    assert record["base_executable"].casefold() == r"C:\Users\danie\AppData\Local\workflowy-nexus\python\3.13.7\python.exe".casefold()
    assert not record["system_site_packages"] and record["python_version"] == "3.13.7"
    assert record["distributions"]["uvicorn"] == "0.54.0"
    for name, location in record["imports"].items():
        assert path_type(location).is_relative_to(site), f"noninstalled import: {name}"
    for location in record["sys_path"]:
        lowered = location.casefold().replace("\\", "/")
        assert "fixture-source" not in lowered and "/deploy/fa1d372" not in lowered, "borrowed product/dependencies"
        if "site-packages" in lowered:
            assert path_type(location).is_relative_to(prefix), "borrowed dependency site"
    assert record["shim"]["bytes"] > 0 and record["shim"]["path"].endswith("workflowy-mcp-shim.exe")
    assert record["inventory"] and record["requirements_sha256"]


# @beacon[
#   id=windows-installed-fixture@release-pair,
#   slice_labels=nexus-loading-flow,mci-harness,
#   kind=ast,
#   comment=Requires genuinely differing pristine installed code and ordered Git stamps then joins real SameVersion reselection and explicit forward identities with unchanged installation-tool evidence; relabelled identical products cannot satisfy the pair.,
# ]
def verify_release_pair(record):
    prior, current = record['manifests']
    for installed, manifest in zip(record['installed'], record['manifests']):
        verify_installed(installed, manifest)
        assert manifest['stamp']['SOURCE_IDENTITY_KIND'] == 'git'
        assert manifest['stamp']['SOURCE_COMMIT'] == manifest['commit']
    assert prior['commit'] != current['commit'] and prior['wheel_sha256'] != current['wheel_sha256']
    assert prior['stamp']['SOURCE_COMMIT_TIME'] < current['stamp']['SOURCE_COMMIT_TIME']
    code = lambda manifest: {k: v for k, v in manifest['product'].items() if k != 'workflowy_mcp/_build_identity.py'}
    assert code(prior) != code(current), 'different labels or stamps on identical code are not a release change'
    native, selection = record['native'], record['selection']
    assert native['identity_kind'] == 'genuine-private-two-release-install' and native['distinct_release_upgrade']
    assert native['old']['daemon']['commit'] == native['same_version']['daemon']['commit'] == prior['commit']
    assert native['successor']['daemon']['commit'] == current['commit']
    assert len({native[key]['instance_id'] for key in ('old', 'same_version', 'successor')}) == 3
    assert selection['selected_before_same'] == current['commit']
    assert selection['selected_after_same'] == prior['commit']
    assert selection['selected_after_revision'] == current['commit']
    assert selection['install_tools_before'] == selection['install_tools_after_same'] == selection['install_tools_after_revision']


# @beacon[
#   id=windows-installed-fixture@inventory,
#   slice_labels=nexus-loading-flow,mci-harness,
#   kind=ast,
#   comment=Hashes genuine private installed package and dependency bytes against the separately pinned pristine wheel; records all nine root-module origins base/venv paths freeze and real shim without importing the server or redirecting product imports.,
# ]
def installed_inventory(manifest_path: str, deployment_path: str, output: str) -> dict:
    """Observe an actual noneditable installation before test instrumentation lands."""
    from workflowy_mcp.daemon_identity import installed_identity
    manifest = json.loads(Path(manifest_path).read_text(encoding="utf-8-sig"))
    deployment = json.loads(Path(deployment_path).read_text(encoding="utf-8-sig"))
    prefix = Path(sys.prefix)
    site = prefix / "Lib/site-packages"
    imports = {name: importlib.util.find_spec(name).origin for name in ("workflowy_mcp", *ROOT_MODULES)}
    product = {name: digest((site / name).read_bytes()) for name in manifest["product"]}
    identity = installed_identity()
    shim = Path(deployment["shim_executable"])
    config = (prefix / "pyvenv.cfg").read_text().lower()
    inventory = {path.relative_to(prefix).as_posix(): {"bytes": path.stat().st_size, "sha256": digest(path.read_bytes())}
                 for path in sorted(prefix.rglob("*")) if path.is_file()}
    record = {"schema": 1, "commit": identity.commit, "identity_kind": identity.identity_kind,
              "prefix": str(prefix), "base_prefix": sys.base_prefix, "executable": sys.executable,
              "base_executable": sys._base_executable, "python": sys.version,
              "python_version": ".".join(map(str, sys.version_info[:3])), "sys_path": sys.path,
              "system_site_packages": "include-system-site-packages = true" in config,
              "imports": imports, "product": product, "inventory": inventory,
              "distributions": {dist.metadata["Name"].lower(): dist.version for dist in importlib.metadata.distributions()},
              "shim": {"path": str(shim), "bytes": shim.stat().st_size, "sha256": digest(shim.read_bytes())},
              "requirements_sha256": digest(Path(deployment["requirements_lock"]).read_bytes()),
              "deployment": deployment, "wheel_sha256": manifest["wheel_sha256"]}
    Path(output).write_text(json.dumps(record, indent=2), encoding="utf-8")
    verify_installed(record, manifest)
    return {key: record[key] for key in ("commit", "identity_kind", "prefix", "base_executable", "wheel_sha256")}
