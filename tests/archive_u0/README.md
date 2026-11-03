# Archive U0 development lanes

This is test support, not a product archive command. No data is committed.
`fixture-pins.json` freezes the ten adopted input files' exact bytes. The
external `fixture-manifest.json` dispositions F1–F10 and records real shapes;
F3 is explicitly the 03:41:24 successor F3′, not the rotated original.

Set `NEXUS_ARCHIVE_FIXTURE_ROOT` to the private adopted U0 directory, then use
the project's runner with `--files tests/archive_u0/adoption_lane.py` (and the
credential-unsetting environment required by the program). These lane filenames
do **not** match ordinary pytest discovery: an unselected lane is not a passed
or skipped real-size cell. Explicitly selecting a lane without the environment,
missing files, wrong hashes, or unavailable required fixtures fails loudly.
Small loader cells in `tests/test_archive_u0_fixtures.py` are ordinary tests,
not a substitute for real-data or native acceptance.

Canonical files stay on DrvFs; the default runner executes code in an ext4
clone. All such results are **WSL development evidence**, not Windows/product
benchmarks. Private/native B1 waits for daemon-fixes U01; no private Windows
rig or production daemon is started here. The original author snapshot is not
deleted by this tooling: its disposal belongs to the Conductor after parallel
consumers have adopted it.
