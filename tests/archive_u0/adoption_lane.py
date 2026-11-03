"""Explicit --files lane; intentionally absent from ordinary test discovery."""

from archive_u0.fixtures import adopt_copies, fixture_root, load_fixture


def test_adopted_real_corpus():
    root = fixture_root()
    manifest = adopt_copies(root)
    assert sum(row["bytes"] for row in manifest["fixtures"]["F2"]["files"]) == 153206511
    assert sum(row["nodes"] for row in manifest["fixtures"]["F2"]["files"]) == 15481
    for fixture_id in ("F1", "F2", "F3", "F4", "F5", "F9"):
        for fixture in load_fixture(root, fixture_id):
            fixture.recheck()
