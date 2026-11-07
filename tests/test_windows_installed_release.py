"""Installed-release qualification controls; native work reuses the one custody rig."""
from __future__ import annotations

import json
import copy
import os
from pathlib import Path
import shutil
from uuid import uuid4

import pytest

from windows_fixture import run_controller, scratch_root, windows_path
from windows_installed_qualification import ROOT_MODULES, verify_installed, verify_release_pair, wheel_manifest


def installed_model(tmp_path):
    prefix = tmp_path / "private-venv"
    site = prefix / "Lib/site-packages"
    record = {"commit": "4" * 40, "identity_kind": "git", "prefix": str(prefix),
              "base_executable": r"C:\Users\danie\AppData\Local\workflowy-nexus\python\3.13.7\python.exe",
              "python_version": "3.13.7", "system_site_packages": False,
              "distributions": {"uvicorn": "0.54.0"}, "product": {"workflowy_mcp/a.py": "hash"},
              "imports": {name: str(site / (name + ".py")) for name in ("workflowy_mcp", *ROOT_MODULES)},
              "sys_path": [str(site)], "shim": {"bytes": 100, "path": str(prefix / "Scripts/workflowy-mcp-shim.exe")},
              "inventory": {"observed": "hash"}, "requirements_sha256": "hash"}
    return record, {"commit": record["commit"], "product": dict(record["product"])}


def test_installed_oracle_accepts_only_full_private_identity(tmp_path):
    verify_installed(*installed_model(tmp_path))


def test_installed_oracle_uses_recorded_windows_paths_on_wsl(tmp_path):
    record, manifest = installed_model(tmp_path)
    old = record["prefix"]
    record["prefix"] = r"C:\private\venv"
    record["imports"] = {name: path.replace(old, record["prefix"]).replace("/", "\\") for name, path in record["imports"].items()}
    record["sys_path"] = [r"C:\private\venv\Lib\site-packages"]
    verify_installed(record, manifest)


@pytest.mark.parametrize("fault", ["synthetic-stamp", "root-module", "overlay", "borrowed-dependency", "system-site", "shim", "freeze"])
def test_installed_oracle_rejects_overlay_and_incomplete_parity(tmp_path, fault):
    record, manifest = installed_model(tmp_path)
    if fault == "synthetic-stamp": record["commit"] = "a" * 40
    elif fault == "root-module": record["product"]["beacon_resolutions.py"] = "different"
    elif fault == "overlay": record["imports"]["workflowy_mcp"] = str(tmp_path / "fixture-source/workflowy_mcp/__init__.py")
    elif fault == "borrowed-dependency": record["sys_path"].append("C:/deploy/fa1d372/Lib/site-packages")
    elif fault == "system-site": record["system_site_packages"] = True
    elif fault == "shim": record["shim"]["path"] = "python.exe"
    else: record["requirements_sha256"] = ""
    with pytest.raises(AssertionError): verify_installed(record, manifest)


def test_pristine_candidate_wheel_matches_all_source_and_nine_root_modules():
    wheel = os.environ.get("NEXUS_QUALIFICATION_WHEEL")
    source = os.environ.get("NEXUS_QUALIFICATION_SOURCE")
    if not (wheel and source): pytest.skip("explicit pristine candidate wheel/source inputs unavailable")
    manifest = wheel_manifest(Path(wheel), Path(source), os.environ["NEXUS_QUALIFICATION_COMMIT"],
                              "e898f3ab50cb256e034e223c60416f0af16176cb")
    assert all(name + ".py" in manifest["product"] for name in ROOT_MODULES)
    assert "workflowy_mcp/daemon_launch.py" in manifest["product"]


def test_windows_private_installed_candidate():
    wheel = os.environ.get("NEXUS_QUALIFICATION_WHEEL")
    source = os.environ.get("NEXUS_RESTART_SOURCE_ROOT")
    native = os.environ.get("NEXUS_RESTART_NATIVE_PYTHON")
    if not (wheel and source and native and shutil.which("pwsh.exe")):
        pytest.skip("explicit native package/source inputs unavailable")
    scratch = scratch_root("NEXUS_RESTART_TEST_SCRATCH") / ("installed-" + uuid4().hex)
    run_controller(Path(__file__).with_name("windows_restart_real.ps1"), scratch,
                   ["-SourceRoot", source, "-NativePython", native, "-Scratch", windows_path(scratch),
                    "-InstalledWheel", windows_path(Path(wheel)), "-InstalledCommit", os.environ["NEXUS_QUALIFICATION_COMMIT"],
                    "-InstallOnly"], budget=900)
    out = (scratch / "controller.stdout.log").read_text(encoding="utf-8-sig", errors="replace")
    err = (scratch / "controller.stderr.log").read_text(encoding="utf-8-sig", errors="replace")
    assert (scratch / "exit-code.txt").read_text().strip() == "0", out + err + str(scratch)
    manifest = json.loads(Path(wheel + ".manifest.json").read_text())
    verify_installed(json.loads((scratch / "installed-inventory.json").read_text()), manifest)
    result = json.loads((scratch / "result.json").read_text(encoding="utf-8-sig"))
    assert not result["started_daemon"]
    print(f"Genuine private installed candidate evidence: {scratch}")


def test_saved_private_installed_inventory():
    saved = os.environ.get("NEXUS_INSTALLED_SAVED_RECORD")
    wheel = os.environ.get("NEXUS_QUALIFICATION_WHEEL")
    if not (saved and wheel): pytest.skip("explicit saved native installation inputs unavailable")
    root = Path(saved)
    source = json.loads((root / "source-manifest.json").read_text())
    assert source["commit"] == os.environ["NEXUS_INSTALLED_SAVED_COMMIT"]
    assert source["tree_hash"] == os.environ["NEXUS_INSTALLED_SAVED_TREE"]
    assert (root / "exit-code.txt").read_text().strip() == "0"
    verify_installed(json.loads((root / "installed-inventory.json").read_text()),
                      json.loads(Path(wheel + ".manifest.json").read_text()))


def pair_model(tmp_path):
    installed, manifests = [], []
    for number, commit in enumerate(('7' * 40, '4' * 40)):
        inv, manifest = installed_model(tmp_path / str(number))
        inv['commit'] = manifest['commit'] = commit
        inv['product'] = manifest['product'] = {'workflowy_mcp/a.py': 'code-' + str(number),
                                              'workflowy_mcp/_build_identity.py': 'stamp-' + str(number)}
        manifest.update(wheel_sha256='wheel-' + str(number), stamp={
            'SOURCE_COMMIT': commit, 'SOURCE_COMMIT_TIME': 10 + number,
            'SOURCE_IDENTITY_KIND': 'git'})
        installed.append(inv)
        manifests.append(manifest)
    old, new = [row['commit'] for row in manifests]
    return {'installed': installed, 'manifests': manifests,
            'native': {'identity_kind': 'genuine-private-two-release-install', 'distinct_release_upgrade': True,
                       'old': {'daemon': {'commit': old}, 'instance_id': 'old'},
                       'same_version': {'daemon': {'commit': old}, 'instance_id': 'same'},
                       'successor': {'daemon': {'commit': new}, 'instance_id': 'new'}},
            'selection': {'selected_before_same': new, 'selected_after_same': old, 'selected_after_revision': new,
                          'install_tools_before': 'same', 'install_tools_after_same': 'same', 'install_tools_after_revision': 'same'}}


def test_release_pair_requires_different_code_and_answering_release_reselection(tmp_path):
    verify_release_pair(pair_model(tmp_path))


@pytest.mark.parametrize('fault', ['same-body', 'same-wheel', 'wrong-stamp', 'same-selection', 'wrong-successor', 'same-instance', 'reinstall'])
def test_release_pair_rejects_label_aliases_and_wrong_handover(tmp_path, fault):
    record = pair_model(tmp_path)
    if fault == 'same-body':
        record['manifests'][0]['product']['workflowy_mcp/a.py'] = record['manifests'][1]['product']['workflowy_mcp/a.py']
    elif fault == 'same-wheel':
        record['manifests'][0]['wheel_sha256'] = record['manifests'][1]['wheel_sha256']
    elif fault == 'wrong-stamp':
        record['manifests'][0]['stamp']['SOURCE_IDENTITY_KIND'] = 'dirty'
    elif fault == 'same-selection':
        record['selection']['selected_before_same'] = record['selection']['selected_after_same']
    elif fault == 'wrong-successor':
        record['native']['successor']['daemon']['commit'] = record['manifests'][0]['commit']
    elif fault == 'same-instance':
        record['native']['successor']['instance_id'] = record['native']['old']['instance_id']
    else:
        record['selection']['install_tools_after_same'] = 'new install'
    with pytest.raises(AssertionError):
        verify_release_pair(record)


def test_saved_genuine_release_pair():
    path = os.environ.get('NEXUS_RELEASE_PAIR_SAVED_RECORD')
    if not path:
        pytest.skip('explicit saved genuine release pair unavailable')
    record = json.loads(Path(path).read_text())
    source = json.loads((Path(path).parent / 'source-manifest.json').read_text())
    assert source['commit'] == os.environ['NEXUS_RELEASE_PAIR_SAVED_COMMIT']
    assert source['tree_hash'] == os.environ['NEXUS_RELEASE_PAIR_SAVED_TREE']
    verify_release_pair(record)
