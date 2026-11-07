"""Narrow real-provider construction trial, never product qualification."""
import json
import hashlib
from pathlib import Path
import struct

from test_windows_deployment import _run_native_contract


# @beacon[
#   id=windows-wmi-fixture@test-real-placement,
#   role=test_real_wmi_first_wrapper_isolation: real provider construction boundary,
#   slice_labels=nexus-loading-flow,mci-harness,
#   kind=ast,
#   comment=Runs real-WMI suspended cmd initialization and first-wrapper placement through the shared owned rig; requires unchanged caller identity exact birth and owned non-visible desktop object plus ordinary probe exit and final cleanup without borrowing product qualification.,
# ]
def test_real_wmi_first_wrapper_isolation():
    scratch = _run_native_contract("windows_wmi_isolation_probe.ps1", "WMI isolation probe: PASS")
    rows = [json.loads(line) for line in (scratch / "wmi-initial-desktop.jsonl").read_text().splitlines()]
    assert len(rows) == 1
    cmd = rows[0]
    assert cmd["primary_thread_state"] == "Wait" and cmd["primary_wait_reason"] == "Suspended"
    assert cmd["primary_user_time_ticks"] == 0 and not cmd["actual_placement"]["available"]
    initial = cmd["initial_desktop"]
    before = bytes.fromhex(initial["before_parameters_hex"])
    after = bytes.fromhex(initial["after_parameters_hex"])
    assert len(before) == initial["original_parameter_bytes"] and len(after) == initial["new_parameter_bytes"]
    assert struct.unpack_from("<II", after) == (len(after), len(after))
    assert before[0x20:0x38] == after[0x20:0x38]  # All three actual standard-handle slots.
    assert before[0x80:0x88] == after[0x80:0x88]  # Original environment pointer, not a replacement environment.
    expected_offsets = {0x38, 0x50, 0x60, 0x70, 0xB0, 0xC0, 0xD0, 0xE0, 0x410, 0x420}
    expected_offsets.update(0xF8 + 24 * index for index in range(32))
    allowed = set(range(8)) | set(range(0xC0, 0xD0))
    for offset in expected_offsets - {0xC0}:
        old_pointer = struct.unpack_from("<Q", before, offset + 8)[0]
        new_pointer = struct.unpack_from("<Q", after, offset + 8)[0]
        if old_pointer:
            relative = old_pointer - initial["original_parameter_address"]
            assert new_pointer == initial["initial_parameter_address"] + relative
            allowed.update(range(offset + 8, offset + 16))
        else:
            assert new_pointer == 0
    assert all(old == new for index, (old, new) in enumerate(zip(before, after)) if index not in allowed)
    length, maximum = struct.unpack_from("<HH", after, 0xC0)
    relative = struct.unpack_from("<Q", after, 0xC8)[0] - initial["initial_parameter_address"]
    assert after[relative:relative + length].decode("utf-16-le") == initial["desktop_readback"]
    assert maximum == length + 2 and after[relative + length:relative + maximum] == b"\0\0"
    placements = [json.loads(line) for line in (scratch / "placement-witnesses.jsonl").read_text().splitlines()]
    wrapper = next(row for row in placements if row["phase"] == "wmi-probe-wrapper" and "desktop_object_witness" in row)
    assert wrapper["parent_pid"] == cmd["pid"] and wrapper["creation_filetime"] > cmd["creation_filetime"]
    assert wrapper["uoi_flags"] & 1 == 0
    assert wrapper["station"] + "\\" + wrapper["desktop"] == initial["desktop_readback"]
    assert wrapper["desktop_object_witness"]["available"] and wrapper["desktop_object_witness"]["same_owned_desktop_object"]
    post = json.loads((scratch / "cim-post-wrapper-placement.jsonl").read_text().splitlines()[-1])
    assert (post["pid"], post["creation_filetime"], post["primary_tid"]) == (cmd["pid"], cmd["creation_filetime"], cmd["primary_tid"])
    assert post["cmd_threads"] and cmd["primary_tid"] in {row["tid"] for row in post["cmd_threads"]}
    for row in post["cmd_threads"]:
        witness = row["placement"]
        assert not witness["available"] or (witness["same_owned_desktop_object"] and witness["uoi_flags"] & 1 == 0)
    exit_row = json.loads((scratch / "wmi-probe-exit.jsonl").read_text().splitlines()[-1])
    assert (exit_row["pid"], exit_row["creation_filetime"]) == (cmd["pid"], cmd["creation_filetime"])
    assert exit_row["actual_owned_handle"] and exit_row["exit_code"] == 0
    cleanup = [json.loads(line) for line in (scratch / "cleanup-summary.jsonl").read_text().splitlines()]
    assert cleanup and all(not row["remaining_owned_pids"] and not row["forced_or_unverified"] for row in cleanup)
    audit = json.loads((scratch / "final-owned-identity-audit.jsonl").read_text().splitlines()[-1])
    assert audit["read_only"] and not audit["matched_live_or_unverified"]
    artifacts = [json.loads(line) for line in (scratch / "fixture-artifacts.jsonl").read_text().splitlines()]
    assert artifacts and any(row["phase"] == "WMI-first-wrapper" for row in artifacts)
    for row in artifacts:
        # Retained payloads stay directly beneath this known run root, even if
        # the original generated source was removed by a contract's finally.
        data = (scratch / "fixture-payloads" / Path(row["retained_path"].replace("\\", "/")).name).read_bytes()
        assert row["retained_before_execution"] and len(data) == row["bytes"]
        assert hashlib.sha256(data).hexdigest() == row["sha256"]
