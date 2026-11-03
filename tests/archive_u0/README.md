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

## Healthy clone generator (Leg 2)

`generator.py` ports the recon's real-pool/pass model onto the production
archive builder, serializer, hash and parser. `generator_lane.py` selects the
real-pool daily model explicitly. Its 14 MB value is a source-record budget:
whole records, parent/citation closure and both ambiguous real definitions are
retained, so actual output may be larger. No file-size or product limit is
implied. The remap sidecar reports every identity and ambiguous citation.

Each definition gets a fresh six-character base36 core, reserved against all
AP tokens in F1/F2/F3′ and other passes. Internal AP/full-UUID citations follow
the same pass; external citations and bare eight-hex prose stay unchanged.
The latter also denotes commit hashes, so it is not interpreted as an identity
token. For a duplicated source core, citations select earliest `createdAt`,
then lexicographic UUID, per ruling 5ARU0P; the two definitions themselves both
remain with distinct new cores. Real fixtures stay unrepaired. All generated
outputs are new hashes, never historical segment byte-identity claims.

## RT-0 frozen method and observation lane (Leg 2)

Prepare external `baseline/nexus-source.json` from the candidate's git commit,
full tree, `HEAD:src` and exact package-file hashes. Extract the companion's
`scripts/` from b6a33fb (not its changing checkout). Select `method_lane.py`
first; it writes and hash-freezes `baseline/rt0-method.json`. Only afterwards
select `rt0_lane.py`. Three new-process samples per group, no warm-up, record
phase timings, load average, owned PID/creation identity, payloads and RSS.
The 300-second whole-child observation bound is **test censoring only**, never
a product timeout. A censored phase has no invented finite median or range.

The adapter uses registered NEXUS handlers, serialization and the cut's exact
`read_program`/`plan_cut`. Its fixture `get_node` substitutes for upstream GET;
the supplied Dock vocabulary substitutes for the tab settings read. The exact
pinned YAML parser is extracted verbatim into the authorized `oc_view` stub
to avoid client construction and cross-tree module-path contamination. There
is no MCP transport, recovery loop, daemon process or Windows qualification.

Run no generator/helper/other lane during sampling. Each sample's exact owned
child is joined (or killed at the frozen bound); only its owned runtime tree
is removed, while progress, logs and exports remain outside the repository.
Later runs use unchanged harness bytes and method, supply
`NEXUS_ARCHIVE_CUT_SOURCE` and a distinct `NEXUS_ARCHIVE_RT0_LABEL`, and update
the external source-provenance record to the actual candidate. The baseline
receipt is never overwritten. Candidate comparisons must use the frozen
finite/censored envelope rule, not a threshold chosen after seeing a result.

## RT-1 before-append goldens

`golden_lane.py` uses the real nine-file store and F3′ as its live view. Capture
B0 with `NEXUS_ARCHIVE_GOLDEN_MODE=freeze`; the default mode re-checks existing
goldens and fails if any expected file/hash is missing or wrong. Prepare
`goldens/nexus-source.json` with the committed candidate's provenance first.
Outputs stay under the external `goldens/` directory: inventory/state/parent
rows, nine file-root reads, three archived-AP reads, 16 verbs with both include
flags, and render/sift queries for the four supplied Manager lens definitions.
The lenses are explicit inline equivalents; no live persisted config is read.

Payloads are exact UTF-8 strings or stable-key JSON of returned structures,
with no content normalization. Existing grep/scry windows and headings-only
render choices are fixed query definitions, not product limits or whole-history
completeness claims. Appends are not exercised here: later units reuse these
queries and retained bytes, and must disposition intentional new-unit output
changes rather than silently repin a golden.
