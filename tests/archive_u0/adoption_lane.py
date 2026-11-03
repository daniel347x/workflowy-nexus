"""Explicit --files lane; intentionally absent from ordinary test discovery."""

from archive_u0.fixtures import adopt_copies, fixture_root, load_fixture


def assert_frozen_shapes(manifest):
    """Tripwires for the counts measured on the exact committed input pins."""
    facts = manifest["snapshot_facts"]
    assert facts["nodes"] == 53255
    assert facts["delta_from_original_F3"] == {"nodes": 1219, "bytes": 3464742}
    for core, count, size in (("Z362II", 2825, 85148517), ("76BXW7", 2716, 35193720)):
        assert facts["programs"][core]["nodes"] == count
        assert facts["programs"][core]["compact_record_bytes"] == size
    assert facts["conductor_states"]["54KY9F"]["version"] == "v1084"
    assert facts["conductor_states"]["X772BQ"]["version"] == "v1230"
    assert facts["F4"]["dependent_nodes_including_cycles"] == 89
    assert facts["blank_name"]["name"] == ""
    assert facts["unexported_session_block"]["nodes"] == 450
    assert facts["unexported_session_block"]["compact_record_bytes"] == 4677550
    assert facts["F5_real_day"]["nodes"] == 1378
    assert facts["F5_real_day"]["compact_record_bytes"] == 17485378
    assert manifest["snapshot_envelope"]["snapshot_timestamp"] == "2026-11-03T08:41:24.035073+00:00"
    assert manifest["fixtures"]["F3"]["original"]["availability"] == "unavailable"
    for fixture_id in ("F6", "F7", "F8"):
        assert manifest["fixtures"][fixture_id]["availability"] == "generator-only"
    assert manifest["fixtures"]["F10"]["availability"] == "unavailable"


def test_adopted_real_corpus():
    root = fixture_root()
    manifest = adopt_copies(root)
    assert_frozen_shapes(manifest)
    assert sum(row["bytes"] for row in manifest["fixtures"]["F2"]["files"]) == 153206511
    assert sum(row["nodes"] for row in manifest["fixtures"]["F2"]["files"]) == 15481
    # Adoption already loaded and hash-checked every F1/F2/F3 input. Do not
    # parse the 212 MB snapshot a second time in the same process.
    for fixture_id in ("F4", "F5", "F9"):
        for fixture in load_fixture(root, fixture_id):
            fixture.recheck()
