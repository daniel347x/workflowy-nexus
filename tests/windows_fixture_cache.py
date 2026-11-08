"""TEST ONLY: bootstrap saved real data into the isolated fake account.

The original saved-data copy is read-only. Node payload bytes/values are never
reported; only hashes/counts/times are retained in the preparation receipt.
"""
import hashlib
import html
import json
import os
from pathlib import Path
import re
import time
import uuid


def fixture_records(reserved_cores=()):
    root = str(uuid.uuid5(uuid.NAMESPACE_URL, "daemon-fixes/u01/private-program-container"))
    seals = str(uuid.uuid5(uuid.NAMESPACE_URL, "daemon-fixes/u01/private-seals"))
    live = [{"id": root, "name": "U01 private program fixtures", "note": "", "parent_id": None, "priority": 0},
            {"id": seals, "name": "U01 private seals", "note": "", "parent_id": None, "priority": 1}]
    programs, archives = [], []
    used = set(reserved_cores)
    serial = int("U01000", 36)
    for number in range(240):
        while True:
            value, core = serial, ""
            serial += 1
            while value:
                value, digit = divmod(value, 36)
                core = "0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZ"[digit] + core
            if core not in used:
                used.add(core)
                break
        node = {"id": str(uuid.uuid5(uuid.NAMESPACE_URL, "daemon-fixes/u01/" + core)),
                "name": f"[ap:{core}] PROGRAM · U01 fixture {number}", "parent_id": root,
                "note": "```yaml\nprogram_interface:\n  version: 1\n```", "priority": number}
        programs.append({"core": core, "id": node["id"], "archived": number >= 220})
        if number < 220:
            live.append(node)
        else:
            child = {"id": str(uuid.uuid5(uuid.NAMESPACE_URL, "daemon-fixes/u01/child/" + core)),
                     "name": "Archived fixture child", "note": "fixture only", "parent_id": node["id"], "priority": 0}
            archives.append([node, child])
    return live, archives, {"container": root, "seals_dock": seals, "programs": programs}


def fixture_payload(snapshot: Path, *, with_metadata=False):
    with snapshot.open(encoding="utf-8") as stream:
        wrapper = json.load(stream)
    payload = wrapper["nodes_export"]
    reserved = {core.upper() for node in payload["nodes"]
                for core in re.findall(r"\[ap:([a-z0-9]+)\]", re.sub(r"<[^>]+>", "", html.unescape(str(node.get("name", "")))), re.I)}
    live, archives, descriptor = fixture_records(reserved)
    if os.environ.get('D2_SEMANTIC_QUALIFICATION'):
        from windows_semantic_qualification import corpus
        semantic, descriptor['semantic'] = corpus()
        assert not {node['id'] for node in payload['nodes']}.intersection(node['id'] for node in semantic)
        live += semantic
    if os.environ.get('D2_WHOLE_WORK_QUALIFICATION'):
        from windows_whole_work import corpus, upstream_nodes
        whole, descriptor['whole_work'] = corpus(Path(os.environ['D2_NATIVE_LANE']))
        changes = upstream_nodes(Path(os.environ['D2_NATIVE_LANE']))
        whole = [changes.pop(row['id'], row) for row in whole]
        whole += list(changes.values())
        assert not {node['id'] for node in payload['nodes']}.intersection(node['id'] for node in whole)
        live += whole
    payload["nodes"] += live
    payload["_total_fetched_from_api"] = len(payload["nodes"])
    return (payload, live, archives, descriptor, wrapper.get("snapshot_timestamp")) if with_metadata else payload


# @beacon[
#   id=windows-wsl-fixture@saved-cache,
#   role=prepare: private full-size saved-data fixture,
#   slice_labels=nexus-loading-flow,mci-harness,
#   kind=ast,
#   comment=Bootstraps unchanged saved nodes and private program or semantic-job nodes into actual private lineage; writes selected FILE parser inputs before execution and preserves actual private upstream effects across full-size fetches without reporting account content.,
# ]
def prepare(snapshot: str) -> dict:
    source = Path(snapshot)
    started = time.time()
    with source.open("rb") as stream:
        digest = hashlib.file_digest(stream, "sha256").hexdigest()
    payload, live, archived, descriptor, timestamp = fixture_payload(source, with_metadata=True)
    count = len(payload["nodes"]) - len(live)
    # A saved S02 envelope is never a legacy bootstrap candidate, even if its
    # account field is changed. Keep the exact node values, not real-account
    # lineage: the production bootstrap itself creates the fake account's base.
    wrapper = {"snapshot_timestamp": timestamp, "nodes_export": payload}
    target = Path(os.environ["WORKFLOWY_MCP_TEST_RUNTIME_DIR"]) / "nodes_export_cache" / source.name
    target.parent.mkdir(parents=True, exist_ok=True)
    with target.open("w", encoding="utf-8") as stream:
        json.dump(wrapper, stream, ensure_ascii=False)
    from workflowy_mcp.archive_store import remember_archive_folder_from_reply
    from workflowy_mcp.client.api_client_etch import WorkFlowyClientEtch
    from workflowy_mcp.node_archive import build_archive_document, serialize_archive
    folder = target.parent.parent / "fixture-archives"
    folder.mkdir(exist_ok=True)
    archive_bytes = 0
    for records in archived:
        document = build_archive_document(records,
            nest=WorkFlowyClientEtch.__new__(WorkFlowyClientEtch)._build_hierarchy,
            node_id=records[0]["id"], name="fixture", description=None,
            exported_at="2026-11-03T00:00:00Z", source_cache={"epoch_number": 1, "epoch_id": "fixture", "adopted_sequence": 0})
        data = serialize_archive(document).encode()
        (folder / (records[0]["id"] + ".json")).write_bytes(data)
        archive_bytes += len(data)
    remember_archive_folder_from_reply({"archive_folder": str(folder)})
    (Path(os.environ["D2_NATIVE_LANE"]) / "fixture-programs.json").write_text(json.dumps(descriptor, indent=2))
    if descriptor.get('semantic'):
        from windows_semantic_qualification import SOURCE
        (Path(os.environ['D2_NATIVE_LANE']) / 'semantic-input.py').write_bytes(SOURCE.encode())
    if descriptor.get('whole_work'):
        (Path(os.environ['D2_NATIVE_LANE']) / 'whole-source.py').write_text(
            'def whole_first():\n    return "private Cartographer body"\n\ndef whole_second():\n    return 2\n', encoding='utf-8')
        if os.environ.get('D2_SEMANTIC_JOB_QUALIFICATION'):
            for case in ('lost', 'adopt', 'failed'):
                (Path(os.environ['D2_NATIVE_LANE']) / ('semantic-' + case + '.py')).write_text(
                    f'def c143_{case}_first():\n    return "private semantic body"\n\ndef c143_{case}_second():\n    return 2\n',
                    encoding='utf-8')
    return {"source_sha256": digest, "source_bytes": source.stat().st_size, "node_count": count,
            "private_snapshot": str(target), "lineage_rebound_via_legacy_bootstrap": True,
            "private_live_node_count": len(payload["nodes"]), "synthetic_live_nodes": len(live),
            "archive_files": len(archived), "archive_nodes": sum(map(len, archived)), "archive_bytes": archive_bytes,
            "started": started, "completed": time.time()}
