# Windows NEXUS installation, start and update

Cold start, install-only selection and planned replacement have distinct entry
points. **Restart updates to newest main by default**; `-SameVersion` is the
offline warm restart. The commands below run from PowerShell 7, not as
administrator. The scripts add no confirmation prompt and restart no MCP host;
the first Windows Allow prompt is described below.

## First adoption and explicit updates

```powershell
& .\scripts\Update-WorkflowyNexus.ps1 -Revision main
# Or choose exactly one published commit:
& .\scripts\Update-WorkflowyNexus.ps1 -Revision <full-40-hex-sha>
```

This is also the one-command adoption path from an old uvx/cache installation:
no existing selected record is needed. The old daemon, shims and broker keep
running unchanged. `main` is queried **once**, and the resulting full SHA is
used for installation and recorded. Installation requires uv, Git and access to
the source/dependencies; subsequent starts do not. `-Source` accepts a Git URL
(with or without `git+`). Update-only source precedence is parameter,
`WORKFLOWY_NEXUS_SOURCE`, Desktop's preserved source env or legacy `--from`, then
the GitHub repository URL. An old `@ref` after `.git` is replaced by the explicit
revision. Private-source credentials formerly in Desktop's args are kept in
that entry's `env.WORKFLOWY_NEXUS_SOURCE`, not in the selected record.

The default deployment root is `%LOCALAPPDATA%\workflowy-nexus`; override it
with `-DeploymentRoot` or `WORKFLOWY_NEXUS_DEPLOYMENT_ROOT`. The shared base
interpreter lives at `python\<exact-version>\python.exe`, outside all commit
directories and outside uv's cache. Each `deploy\<sha>\` holds:

- `venv\`: installed NEXUS and all dependencies, copied rather than linked to
  uv's cache. Every commit using the same Python version shares that owned base.
- `requirements.lock`: the complete installed `uv pip freeze` export, including
  transitive versions and NEXUS's full Git SHA; `deployment.json` records its
  SHA-256, the Python version, source identity and executable paths.

Installation compiles bytecode, runs the credential-free CLI help, warms the
framework/parser imports and verifies the installed code's commit before
selection. It starts no daemon. A completed environment is **built once**:
choosing its SHA again reuses the same Python/dependencies, without resolution.
The export is a receipt of this installed set, not a promise that deleting the
deployment and resolving its unconstrained source anew reproduces those bytes.
Keep the deployment directory for exact rollback. Install scratch/cache lives
under this root too, separate from the ordinary uv cache and tool directory.

Python starts at **3.13.7**. Later updates keep the selected installation's exact
Python version; they do not float to a newer patch. A new commit that requires
another Python fails with the dependency installer's explanation rather than
changing Python automatically. To choose a different base deliberately, pass
`-PythonVersion <version>` to `Update-WorkflowyNexus.ps1` for a new installation.
That choice is recorded and subsequent updates keep it. Reselecting a completed
commit always retains its already-installed Python and packages, including on
rollback.

The first Python install is built and bytecode-warmed in a staging directory,
then published with its completion record by one atomic directory rename. A
failed or interrupted install cannot expose a half-installed shared runtime.
Once published, updates reuse it directly: no Python install/find/download,
rewrite or removal, including while a daemon runs from it. Only new commit
venvs/packages are built; `selected.json` stays schema v1 and its
`python_runtime_path` names the shared base.

**First activation must be attended:** Windows firewall rules name executable
paths. The first daemon start from this stable path raises one Allow prompt, so
Dan must be at the desktop for that cold activation. Later commit updates keep
the same listening image path and raise none. A deliberate Python version
change means a new path and one new Allow. Start (including the start step of
Restart) makes one read-only, bounded observation of the actual listening image
and its enabled inbound Public-profile TCP rules. It creates, changes and
removes no firewall rule.

**Symptom:** WSL calls can time out while the start says the listener is ready,
because Windows does not filter loopback. Look on the Windows desktop for
Python's Allow prompt, possibly behind other windows, and click **Allow**. A
start with image-level Block evidence prints one plain line saying WSL agents
may be blocked and naming that action. Unreadable/slow evidence or no standing
Allow prints one line saying access is **unknown**; a standing broad Allow or
loopback-only listener prints nothing extra. This is application-rule evidence,
not an end-to-end WSL connectivity proof. It does not gate startup, change exit
codes, retry, or wait for a click.

Windows can add its Query User Block about two seconds after bind. The notice
does not depend on that rule appearing: a new image with no standing Allow is
already unknown, so it reports then, without a sleep or repeated check. The
same one-shot check runs when start leaves an existing listener alone, using
that listener's actual image rather than the selected installation's path.
Dry-run, Update, Get and offline reselection perform no firewall observation.
The optional read is bounded at eight seconds and failure only changes that
informational line; it adds no timeout to daemon work or the restart protocol.
In the detached CIM form below, the line is in `stdout.log`, not just a visible
console window.

## Update and warm-restart, in one command

To update to newest `main` and warm-restart, including while programs run:

```powershell
& .\scripts\Restart-WorkflowyNexusDaemon.ps1
```

To choose a commit (including rollback), or to restart the running version:

```powershell
& .\scripts\Restart-WorkflowyNexusDaemon.ps1 -Revision <short-or-full-commit-sha>
& .\scripts\Restart-WorkflowyNexusDaemon.ps1 -SameVersion
```

The three forms are:

- **No flags:** resolve newest `main` once and install/select it while the old
  daemon still serves. An install/network failure restarts nothing; the error
  names `-SameVersion` for an offline restart.
- **`-Revision <commit>`:** resolve a short hash or full 40-hex SHA once, then
  install/select that commit. Ambiguous or unknown prefixes fail with candidates
  before any drain. An already-installed commit is reselected without
  reinstalling; use this same form to roll back.
- **`-SameVersion`:** restart the commit the answering daemon reports, even if a
  later install-only update changed the selection. This reselects that installed
  commit with **no installation or network**. If no daemon answers, use the
  selected version. It works with GitHub unreachable.

The script prints the from-commit and to-commit before draining. Every form then
drains, waits and verifies the daemon against **that exact target commit**, under
a new instance ID. Exit 0 is that guarantee, not just an open port.
`-Revision` together with `-SameVersion` is an error and restarts nothing.
There is no `-Update` flag. No form clears uv's cache.

The command reads the existing broker bearer and daemon snapshot, opens an OS
handle on that daemon's own PID, then requests its drain with the observed
instance ID. Accepted whole work finishes, including queued Cartographer jobs,
children, final deliveries and refreshes. New work receives typed `restarting`
with retry advice and is not dispatched. User cancellation is unchanged.

Progress is printed while the old process drains. The command waits for that
**process handle**, without a deadline: a dark listener or `phase: exiting` is
not process exit. It then calls the start entry point below and waits for
`running`. Exit 0 means the old process exited and a new instance is answering
with the selected deployment's commit; a shim-started successor on another
commit is reported as an error, not silently accepted. Nothing is killed and
the broker, Chrome and MCP hosts are not restarted.

Once whole work is drained, the old HTTP runner gracefully closes its established
legacy MCP notification GETs and modern `subscriptions/listen` streams. Modern
listeners receive the SDK's final result frame and can re-listen on the successor.
Outstanding accepted POST replies still finish under uvicorn's
unbounded connection/task wait; existing lifespan teardown ends the sessions
afterward. Signal/Ctrl+C shutdown is unchanged.

A rollback successor that predates `/drain` is verified through its existing
read-only `/_nexus/restart` snapshot, with the same exact-commit/new-instance
checks. This does not give that older daemon the new whole-work drain: a later
restart *from* a pre-drain version still needs its older shutdown routine.

N06's existing drain-attempt bound is 3600 seconds, lengthen-only via
`-DrainTimeoutSeconds` (or `WORKFLOWY_MCP_DAEMON_DRAIN_TIMEOUT_S`). It never cuts
work: an overlong attempt returns the daemon to `running` and the command exits
1 naming the failure. Run the restart again when desired. No confirmation or
new work-duration limit is added.

If TCP is already listening while the daemon is still performing its startup
refresh, the command waits for that refresh before requesting the next drain.

After the joined work, the old daemon writes
`<jobs_root>/.lifecycle/<account_scope>/drained.json` before requesting exit.
The successor performs one full coalesced cache refresh before admitting work,
so recently acknowledged nodes and AP-IDs resolve. Initialize/discovery remain
available with `phase: starting`; work gets typed `restarting` meanwhile. The
record is consumed after the attempt, including failure: a failed refresh is
logged and the successor serves its ordinary warm-start cache, without a retry
loop or launch refusal. A start without that record behaves as before.

The command uses `WORKFLOWY_BROKER_TOKEN`, else the existing per-user
`broker_token` file; it never creates a token. HTTP dial-host, port and path use
`WORKFLOWY_MCP_HTTP_DIAL_HOST`, `WORKFLOWY_MCP_HTTP_PORT` and
`WORKFLOWY_MCP_HTTP_PATH` (defaults `127.0.0.1`, `8766`, `/mcp`). Deployment and
API/config parameters are passed to the start entry point.

### From an agent in WSL: detach, then read the files

Do not pipe the long Windows restart command's output back into WSL. Use a
short CIM launcher that starts a separate Windows process with all three
standard streams redirected to files. The wrapper records the command's exit status;
the launcher PID is not the daemon PID and is not the success result.

From WSL (adjust the repository path if installed elsewhere):

```bash
mkdir -p /mnt/c/tmp/nexus-restart
rm -f /mnt/c/tmp/nexus-restart/exit-code.txt
: > /mnt/c/tmp/nexus-restart/stdin.txt
cat > /mnt/c/tmp/nexus-restart/run.ps1 <<'PS'
$ErrorActionPreference = 'Stop'
$code = 1
try {
    & 'E:\__daniel347x\__Dan_Root\__repos\workflowy-nexus-mcp-tools\scripts\Restart-WorkflowyNexusDaemon.ps1'
    $code = $LASTEXITCODE
} catch { Write-Output $_.Exception.Message }
[IO.File]::WriteAllText('C:\tmp\nexus-restart\exit-code.txt', [string]$code)
exit $code
PS
pwsh.exe -NoProfile -NonInteractive -Command '
$run="C:\tmp\nexus-restart"
$exe=Join-Path $PSHOME "pwsh.exe"
$line="{0}{1}{0} /d /s /c {0}{0}{2}{0} -NoProfile -NonInteractive -ExecutionPolicy Bypass -File {0}{3}{0} >{0}{4}{0} 2>{0}{5}{0} <{0}{6}{0}{0}" -f [char]34,$env:ComSpec,$exe,"$run\run.ps1","$run\stdout.log","$run\stderr.log","$run\stdin.txt"
$r=Invoke-CimMethod -ClassName Win32_Process -MethodName Create -Arguments @{CommandLine=$line}
if($r.ReturnValue -ne 0){throw "Process creation failed: $($r.ReturnValue)"}
$r.ProcessId
' < /dev/null
```

That launcher returns immediately; it uses Windows' existing process-creation
interface, not a new service. `Start-Process` with redirected streams kept its
calling PowerShell alive in the WSL qualification, so it is not the documented
detachment form. To warm-restart without updating, add
`-SameVersion` to the command in the wrapper. To pin or roll back, add
`-Revision <short-or-full-commit-sha>`. Read progress and, after the command
finishes, its status:

```bash
cat /mnt/c/tmp/nexus-restart/stdout.log
cat /mnt/c/tmp/nexus-restart/stderr.log
cat /mnt/c/tmp/nexus-restart/exit-code.txt
```

An absent `exit-code.txt` means the command has not reported completion. `0`
means the old process exited and the reported new instance serves exactly the
chosen commit; `1` means failure, explained in the logs. Do not infer completion
from a dark port, a launcher exit or `phase: exiting`. Use a different run
directory for concurrent invocations so their logs/status do not overwrite one
another. The detached form is exercised by
`tests/test_windows_restart_real.py` with private native Windows daemons,
including accepted work and an idle GET/SSE stream.

The original U01 native qualification keeps its **test-only hidden start seam**:
it dot-sources the real restart coordinator and substitutes
`Invoke-NexusStartStep`. The separate
`test_windows_restart_real.py::test_windows_production_start_restart_real_daemon`
selects actual cold Start, real-WMI SameVersion Restart and selected-revision
Start without that substitution. Its earliest interpreter checkpoint observes
append rights, distinct same-file slots, the noninherited read-lifetime handle,
ordinary live reads and DeleteFile sharing failure, alongside both independent
no-console calls; staged Toolhelp censuses also identify actual native threads,
including the newly started `nexus-output-file` worker at adoption and the
fixture's last finalization checkpoint. These staged facts are not a continuous
descendant or post-exit thread census. It does not
capture output or change product handles. Set
`NEXUS_RESTART_NATIVE_PYTHON` to a native
dependency interpreter, `NEXUS_RESTART_SOURCE_ROOT` to the exact Windows source
tree and `NEXUS_RESTART_TEST_SCRATCH` to a private WSL scratch directory, then run
that file through `scripts/run_tests.py --files`. Its borrowed base interpreter
must be the already-allowed Windows Python image; never approve a firewall
prompt for a test. No production port or real API/broker credentials are used.

Shared support is `tests/windows_fixture.py` / `windows_hidden_fixture.ps1`.
The custodian opens the existing non-visible per-logon station by NULL name,
records its actual name and creates one fresh record-first owned desktop.
Controllers start there suspended with hidden console attributes and file-only
output by default; fresh station flags with WSF_VISIBLE clear are persisted
before every resume. The real CIM provider creates its test cmd suspended and
without a console. Because it ignores the desktop property, the rig installs a
fully read-back initial parameter copy before the first instruction, preserving
command, environment and standard handles while selecting the owned desktop.
The first wrapper must report that actual non-visible station and the same
owned desktop object before proceeding. This is test-only initialization, not
relocation of a running process or evidence of placement at WMI Create birth. Only owned
desktop/handle/process custody is released, never another desktop or station.
Containment is not the daemon no-console oracle: the runtime separately records
GetConsoleProcessList and a fresh CONOUT$ open, and window inventories include
invisible windows. Unrun cells supply no native placement/absence evidence.
Python fixture children receive `-B` before their first `.pth` executes, because
`-I` ignores the equivalent environment setting when borrowing dependencies.
Ownership is persisted before resume and each venv interpreter records itself
before server imports. Every exit path requests an ordinary fixture drain where
possible, then sweeps only matching creation-time/image identities using OS
handles. Native creation atomically assigns an unlimited test-only Windows job;
a separate hidden custodian holds its handle until cleanup and audit finish.
This covers children created before the ledger, including suspended children.
Cleanup stops failed creators, records and individually checks each descendant,
and never terminates a job as a group. A missing job is a lost-custody failure,
not process-exit evidence. The detached-notice contract retains real hidden CIM
starts through the actual short WSL-side CIM issuer, outside the controller
job: explicit scratch injection and first-statement wrapper/reader records
cover those out-of-parent-tree processes, with a final exact-identity audit.
WMI returns a PID rather than atomically joining the job. The rig verifies its
unique command, birth and image, persists custody and joins the unlimited job
while the cmd is still suspended/no-window; no instruction or descendant runs
during that creation-to-adoption interval.
Each run retains source/support SHA-256s and the generated payload bytes, `result.json`,
`owned-processes.jsonl`, interpreter `process-records/`, console/window witnesses
and `cleanup.jsonl`, job cleanup summaries and a final read-only identity audit
under its scratch. Synthetic `a…` / `b…` deployment identities
are labeled separately from the actual source commit/tree. This loopback lane
alone is not evidence of natural WSL resets or full-size cold-cache readiness.

For private installed-release qualification, `NEXUS_QUALIFICATION_WHEEL` and
`NEXUS_QUALIFICATION_COMMIT` select a separately built pristine, noneditable
wheel and its genuine source stamp. The test-only preparation delegates venv
creation, full freeze, identity checks, deployment manifest and selection to
the real installer. It substitutes the existing allowed base for runtime
acquisition and the pinned wheel for the Git install argument; setup commands
use the existing record-first contained starter. This does not prove unmodified
Update runtime acquisition. Test support occupies a separately hashed directory
containing no product modules; no borrowed dependency site or product overlay
is added. Installed byte evidence covers the package, all nine root modules,
dependency inventory and real shim executable. Restarting this single candidate
does not prove a different-release upgrade or differing-selection reselection.
For that separate cell, `NEXUS_QUALIFICATION_PRIOR_WHEEL` and
`NEXUS_QUALIFICATION_PRIOR_COMMIT` add a second genuinely stamped installation.
The same controller starts the prior release while selection names the current
one, checks that SameVersion reselects the answering prior release without an
installation tool, then explicitly hands over to the already installed current
revision. Both complete package inventories and distinct source bodies are
required; this is not stock Update fetching Git or native-shim replacement proof.
The native setup selector is
`test_windows_installed_release.py::test_windows_private_installed_candidate`;
the real WSL lane accepts the same explicit wheel inputs. Saved-inventory
verification is not another native execution.

For seeded startup qualification, `D2_STARTUP_QUALIFICATION=provider` selects
configured clean-terminal roots, durable failures/warnings and
busy/protected/current-head states on the three actual interpreters. The
`exceptions` selection instead covers an absent central discovery directory,
the jobs-only test override, explicit file-logging-zero early return, and native
directory ACL failures. Each chain retains the same lifecycle/jobs root across
replacement so the actual drained marker still requires the protected refresh.
Each installed interpreter still reaches the unchanged lifespan call. Only
private seeds, native sharing/ACL faults and labelled memory/current-head inputs
are added; the collector delegates unchanged. Exact before copies, hashes,
expected removals/keeps, real caller stack and scan cost are retained under
`startup-evidence/`. The missing-directory case changes discovery after capture
adoption, so it proves root absence independently of the real launcher's existing
canonical capture directory. All fixture and scan costs remain inside the normal
full-size launch-to-first-useful-call stopwatch. Flag zero is an explicit GC
exception, not a claim that HTTP capture is disabled or all files are bounded.
The `faults` selection keeps configured roots throughout and isolates native
unreadable-root startup before ordinary clean and durable-terminal cases.

`D2_STARTUP_QUALIFICATION=breadth` adds three cells without replaying the
provider and faults selections above: an absent central discovery root beside a
real denied jobs-root ACL, denied configured refresh/explorer roots with
readable legacy `jobs_root/file_refresh` aging still progressing, and the
explicit file-logging-zero early-return exception carrying durable evidence.
Additional seeds cover per-PID failure logs, pending name-bind leftovers,
PID-reuse collisions, seven-day and 3600-second cutoff neighbors, explicit
`CARTO_MARKDOWN_GENERATE` / `CARTO_BULK_APPLY` clean and warning log
dispositions, and live/young/protected/caller/evidence keeps. Shared legacy
diagnostics stay pinned by the denied inventory while independent orphan traces
still age out.

`D2_BROKER_QUALIFICATION=1` removes the inert broker substitution only in this
selected installed lane. The real daemon connection and unchanged Popen create
the actual venv-launcher/base-interpreter chain. Early private support observes
native console primitives, NUL standard slots, exact process identities and
kernel-object exclusion of the daemon's append/read-lifetime handles. Losing,
uncaught-failure and resolved-DEBUG starters are explicitly manual fixture
neighbors, not additional successful daemon auto-spawns. Private WSL browser/MCP
peers exercise the authenticated broker; all three actual daemon generations
must reuse it. A real append handle is held across the unchanged successor
lifespan GC rename, followed by short, real native writes and a next canonical
append. Short WriteFile request sizes are a labelled test injection, not a claim
that the filesystem spontaneously returned a partial write. The broker's
infinite wait has an isolated file-driven fixture stop for exact-owned cleanup;
there is no product stop API, signal-success rule or alternative output sink.
The broker may have a console association on its contained non-visible station;
that is recorded, not called absent or confused with a visible window. Saved
detectors require no visible window and keep association, handle, binding, policy
and file evidence distinct; daemon no-console requirements are unchanged, and
a module-entry or native failure remains a failure, not portable-test transfer.
The broker breadth additions seed aged and young dated generations and pending
leftovers beside the live rollover race, require each producer marker in its own
destination, reconcile public canonical-plus-generation bytes and LFs with the
winner owner after excluding fixture-only seeds, and require time-separated
window observations covering every recorded broker launcher/interpreter. These
are qualification-only extensions, not another broker or startup engine and not
a new retention control.

After a recorded public artifact outage, the explicit
`NEXUS_QUALIFICATION_INSTALL_CACHE_SEED` input can materialize a completed owned
C086 artifact/index cache into a fresh private run. The copy records exact paths,
bytes and hashes, follows no link outside that artifact cache, and borrows no
installed site or credentials. `UV_OFFLINE=1` is scoped only to the real installer
and restored afterward. This disclosed preparation seam leaves package/freeze/
identity checks and the full launch-to-useful-service stopwatch unchanged.

`D2_WHOLE_WORK_QUALIFICATION=1`, alongside the semantic installed lane, adds
public keyed synchronous and asynchronous recursive ETCH plus an actual private
file Cartographer job. Only the upstream HTTP peer is replaced by private data;
family classification, retained wire receipts, GenericJobStore, governor,
Cartographer admission/body/finalizer, final delivery retry and full-size cache
publication remain real. Original reply sockets are deliberately reset. Separate
fixture holds cover body replies, terminal persistence and final publication;
same-key recovery, conflict, UNKNOWN, new-work refusal and exact-successor job
readback are retained. These fixture holds are not product deadlines. The old
process can perform additional real protected refreshes, all measured and checked
against complete canonical refresh lines. This option does not qualify a live
account refresh, every Cartographer job family or native-model reissue.

`tests/test_windows_daemon_fixes_real.py::test_windows_daemon_fixes_real_wsl`
reuses that same native controller with a WSL-reachable bind, real companion
HTTP/SDK/FastMCP/SealClient/probe processes, actual production launch bindings,
isolated headless OpenCode catalogs,
the real four-root `oc.sh seal` path, an old stateful session and SSE,
and a deliberately reset WSL socket immediately before the planned cut. Supply
the native inputs above plus `NEXUS_DAEMON_FIXES_SNAPSHOT` (a WSL path to a
read-only saved full-size snapshot copy); run this timing cell alone with
`--serial`. Optional `NEXUS_WSL_COMPANION_ROOT` and `NEXUS_WSL_CLIENT_PYTHON`
select the unchanged companion checkout and its WSL interpreter;
`NEXUS_WSL_OPENCODE_BINARY` selects the installed headless binary. The fixture
checks the existing inbound Allow for the verified base before non-loopback
bind; it never changes rules. Saved node values are bootstrapped into private
fake-account lineage; successor refresh uses the unchanged refresh owner with
an offline saved-payload fetch, not a live API refresh. The private dataset adds
220 synthetic live program roots and 20 two-node archives using the normal
archive format/reader. Original saved node values remain unchanged and never
appear in receipts.

`D2_IDLE_STREAMS_QUALIFICATION=1` adds the named retained-session cell without
replacing the reset cell: 32 real legacy Python MCP sessions, a legacy GET replay,
the isolated OpenCode connection and 32 modern Claude-Code-shaped protocol replays
stay open through old-process exit. The modern replays probe `server/discover`,
then retain `subscriptions/listen`; they are not signed-in Claude model turns.
Every listen must end with its graceful SDK final frame. The modern cohort
re-listens on the first successor and stays through its next planned exit.
An accepted POST has a delayed wire tail after work reaches zero. The cell
requires the complete original reply, notification EOFs, a completed-drain
record, normal OS-handle exit within a five-second test observation target,
then stale-session 404 and a fresh SDK catalog on the successor. Native QPC,
session/GET/POST counts and response bytes are retained in `idle-cell-verified.json`,
`idle-events-<pid>.jsonl`, `idle-old-exit.json` and `idle-accepted-reply.sse`.
The observation target is not a product shutdown timeout.

Its `wsl-result.json` distinguishes natural reset counts from explicit reset
replay, records equal-size batches and quiescent native handle/detach/GC/memory
samples, then fresh successor identity/read timings. Per-PID `native-final-*.json`
and the native result retain actual exit/accepted-work facts. Readiness latency
uses one WSL monotonic clock; drain-to-call bounds use the native processes'
common QPC plus the measured client-call duration, never a Windows-minus-WSL
wall-clock subtraction. One tagged long transport is retained in the fixture
so GC cannot hide missing close/detach. WSL children are
owned by birth/image and pidfds; failed-observer before-ledger children are
discovered through its private, un-reaped process-group anchor and individually
signalled, never group-killed. OpenCode performs catalog-only GETs in fresh
locations, no model/executor turn. The default seal sample is four synthetic
roots (two live/two archived), not U04's load acceptance;
`NEXUS_WSL_SEAL_SWEEP_SIZE=240` exposes that prepared hundreds-scale dataset for
its owner. With `NEXUS_WSL_ACTUAL_SEAL_SCAN=1`, the first sample instead calls
the candidate's actual `SealScan.run_once` and unchanged listing child against
the private Library, retaining full status, one summary, child identity and
counter/CPU observations beside concurrent agents. The oracle requires an
actual mid-sweep `running` state with no prior answer, same-PID/instance
copied counters, and zero emitted records across every quiet source template;
a wrong token is a genuine native failure, the real CLI exiting 1 with error
status and a single failure summary that retain the previous complete answer
and `as_of`. The unchanged command shape is asserted, including the valid
no-notes-due `--json` tail. Its separate injected
child-return failure checks last-good handling; it is not a native failure
execution. No pane or scanner thread is started. This does not close the
separate integrated D1 outcome matrix. U02's no-console/direct-file qualification remains its focused
extension of these shared start/ownership/evidence interfaces. For output-route
reconnaissance, `D2_OUTPUT_CENSUS=1` adds test-only loaded-image path/SHA-256 and
stream/CRT/native-handle snapshots at the explicit capture boundary, during
the real WSL batches and at drained exit. These observers neither install
capture early nor pre-import the server. File-standard-handle observations
are not no-console/descendant acceptance. Qualify the actual Start/native-shim/CIM
route with both exact file-byte counts and independent console-association,
fresh-CONOUT$ and descendant/window oracles. Every console-capable qualification
tree belongs on the admitted non-visible station with an own record-first
desktop and pre-resume station flags. No mirror or capture-reader proof
substitutes for this production route. `D2_OUTPUT_QUALIFICATION=1` selects the
inert output producers: default-off DEBUG and silent successes stay separate
from 130,000 explicitly emitted stress records, while real GIL-held
faulthandler dumps use both current and retained initial stderr. The independent
post-exit file oracle records bytes, physical LFs, hashes and occurrences; no
accepting-console observer or mirror replay remains. Unfilled A3, descendant,
fault, exit or cold-cost rows remain unproved, even when this selection passes.

`D2_DIAGNOSTIC_QUALIFICATION=1` adds one real WSL tool call to the existing
installed lane. It exercises the actual archive invoker, Scry, export and
resolver with private task-selected archive/cache data, including actual file
disappearance, controlled returned/raised final errors, nested/concurrent and
inherited ownership. The apparatus never marks an archive served or resolves a
notice scope. A separate real reconcile driver/source/journal/sink matrix uses
inert private callbacks to check failure re-entry, unknown KEEP and DEBUG-off
trace retirement. Those callback effects are not a live API write or a complete
Cartographer job. Post-exit file counts remain separate from logical decisions;
the normal whole-work, natural interpreter exit and full useful-service clocks
are unchanged. These selections do not exercise native-model scheduling.
Shell seal samples explicitly pass the selected observer Python as `OC_PY`, so
the existing launcher need not choose its shared dependency fallback. The
focused failing-child check replays a pinned real CLI answer only to seed the
old status, then observes an actual private CLI argument-error exit and full
last-good retention. It is not another successful sweep or an outage/reboot test.

`D2_OBSERVER_QUALIFICATION=1` selects the existing companion observer test owner
inside this same installed lane. Short HTTP/SDK read observations see actual
typed drain advice; the socket watch returns UNKNOWN with its existing rearm
text. Already-open old sessions then exercise actual reopen while new sessions
exercise initialization during a separately witnessed private-port outage.
Delegating attempt records retain the same absolute deadline and original
transport replies. A separate uncapped public read enters its private upstream
before the cut and returns that original complete answer after observer expiry,
while the independent accepted child remains held. Its old-instance origin and
one send are recorded separately from useful successor service.
No framing timeout, execution deadline or
second launch is added. Native interpreter exits, full real-size service clocks
and useful successor identities still have their separate existing witnesses.
The private upstream supplies two synthetic live nodes to the actual node-read
handler, with a one-use hold on the original read; cached data alone cannot
answer `node.read`. A stale SDK rejection received after expiry forbids another
reopen attempt. It is recorded as that late rejection, not an observed SDK reopen.
The outage observer starts after the old interpreter's actual finalization
witness and records either connection refusal or a timed-out TCP observation,
never calling the latter a refusal or proof of OS exit. Existing adapter
framing can finish after its short observer cap; only added recovery is bounded.
Expired clients leave their normal contexts before rearm, as the existing
socket/map consumers do. A distinct untouched old session supplies the outage
reopen observation. A failed retained-client reuse is kept as its own failure,
not reset or relabeled as required-consumer recovery.
This selection does not prove native model scheduling or every map-job/status
or metadata/recheck observation path.

Within the whole-work lane, `D2_SEMANTIC_JOB_QUALIFICATION=1` selects three
genuine public FILE Cartographer jobs instead of replaying the ETCH selection.
The unchanged map consumer observes a deliberately discarded launch answer
after adapter framing, then same-key receipt recovery; a separate deliberately
unparsed launch is adopted from the real active job list. Successful sentinel
resolution uses the actual published cache and inert private extension
suppression vocabulary, not a manufactured match. The third job commits a real
private upstream effect before a controlled subsequent create failure. Its
original runner, diagnostics, source and journals, terminal finalizer and final
cache delivery remain live through drain. Public status recovery can finish on
the successor without holding old-process exit. Delivery faults and private
HTTP failures are explicit test injections; they are not native-model reissue,
live account refresh or proof of every Cartographer family.
`NEXUS_SEMANTIC_ONLY_CASE=folder` narrows the lane to one genuine FOLDER refresh
(`oc_map_refresh --mode folder`): the job is held across a whole drain, its final
cache delivery is held and recorded, published before the old interpreter's
natural exit, and recovered under the same key on both successors. The
delivery-hold contract travels with the lane (`whole-delivery-hold-cases.json`),
because the daemon never inherits the observer's case selector.
`NEXUS_SEMANTIC_ONLY_CASE=markdown-failed` covers the Markdown success and failure
families across drain, with warning retention and silent success. The six
semantic-oracle rows are checked against the per-PID `native-final-<pid>.json`
records the model writes. Bulk refresh, the automatic probe and the FOLDER failure
family remain stated limits; the six-family combined run is not delivered.
The portable public diagnostic fixture separately traverses the real Node
family dispatcher, archive invoker, reader and result finalizer. It preserves
complete archive provenance and live payloads while distinguishing successful
fallback from controlled post-reader returned or raised failures. Its wider
matrix adds full UUID, unique-prefix, archived-child, repeat-clean and
unresolved handles: prefix and AP reads keep full archive provenance with one
DEBUG-muted success; exact-UUID and archived-child reads retain the known
structured-provenance omission with their warning emitted; unresolved input
remains an emitted operation failure. Archive bytes, side effects and the
no-upstream-request invariant are unchanged. This is public-family software
evidence, not another Windows or native-wire claim.

A separate untouched old SDK session also observes recovery with a 90-second
observation cap, recording actual reopen, session generation, complete answer
and useful successor identity rather than relabeling the short observer's late
rejection. The map consumer extension redirects only its launch to an inert
admitted fixture body, not Cartographer; durable status, sentinel reads and
transport recovery use the actual private daemon. An unavailable private-tab
configuration stays an unreadable sentinel, not a missing-symbol or resolved-cache
claim. The independent sentinel observation finishes before the known-job cap is
armed, so its finite framing cannot consume that cap before drain.
The native known-job observation uses a separate 30-second caller budget that
also includes unchanged real CIM controller construction before admission closes;
it is never renewed at the cut. The sentinel keeps its independent 3-second cap.
The consumer distinguishes
known-job expiry, successful-job sentinel warning and pre-launch expiry. Socket
metadata and recheck use real SDK calls with inert session listings/note preludes.
Raw delegated status refusals match the actual drain's restart ID, alongside a
WSL monotonic observation of the cut. This distinguishes a known-job observer
that actually crosses drain from pre-cut expiry without requiring a request to
start after a later file poll notices admission closing. Finite framing overruns
retain their actual duration.
Neither these fixture jobs nor observer expiry certify a completed semantic map
job, native-Claude behavior or every observer path.

`tests/test_windows_launch_exit.py::test_windows_actual_start_and_shim_busy_exit`
selects separate contained public-Start and native-shim cells. A real configured
writer guard produces actual interpreter exit 75 while an unrelated fixture
descendant remains alive. The shim's real descriptor poll is observed without
changing its result; after ordinary guard-holder exit, the retry serves native
stdio initialize, catalog and ping traffic. Exact canonical bytes, both console
oracles, descendant handle exclusion and normal post-drain exit are checked
separately. This focused fixture is not the real WSL workload or a full exit table.
`test_windows_full_stdio_protocol_isolation` uses the same contained fixture to
drive the explicit full-stdio entry, checking protocol-only stdout, no HTTP
output adoption and the actual interpreter's normal EOF exit. Existing standalone
stderr/file logging remains distinct from HTTP canonical capture.
`test_windows_native_early_entry_exits` separately observes native help, malformed
arguments and injected daemon/server import failures on the real package entry.
It distinguishes pre-adoption output from post-adoption failure and records the
actual interpreter's code and file tail; it does not substitute for the remaining
lifespan, storage-fault, occupied-port or full workload exit cases.
The separate `test_windows_native_startup_fault_exits` selects a real isolated
unavailable guard path plus injected failures of the existing logging setup and
async runner dependencies. It verifies interpreter exit and retained diagnostics,
without editing the protected lifespan body or claiming complete traceback-route
multiplicity from an exit-only cell.
`test_windows_native_occupied_port_exit` holds a real exclusive listener on an
owned private port and verifies the actual entry interpreter's exit 3, retained
bind error and late file release. It does not inject a bind exception or use a
production endpoint.
`test_windows_native_launch_file_graph` adds seven owned path/lock/ACL
conditions per binding: normal append, preserved collision, denied rename
handle, locked collision, denied lifetime read, unavailable log directory and
an actual owned-directory ACL denial. Suspended ctypes observers and a
reconstructable C# observation-only source copy retain the real native handle
tables, parent-output exclusions and child venv parameters. The separate
`test_windows_native_acl_launch_file_graph` selects only the ACL case and
verifies restored access after the run. These instrumented binding cells are
labelled separately from unchanged public Start and shim workload evidence;
NUL fallback is best-effort output, not recovered diagnostic bytes or a no-log
start refusal.
Its separate `test_windows_native_suspended_object_graph` selects ten named
object classes in each observed binding: event, mutex, semaphore, waitable
timer, job, section, I/O completion, locked guard and both pipe ends. Exact
parent positives and child exclusions are checked both after creation and
immediately before the original resume, alongside full initial Unicode,
empty and complex environment, command and cwd readback. A held running child
must independently exclude the same objects before its ordinary release. This
is not a debug-create observation of every unchanged public Start/shim target,
every possible object class or an installed-release proof.

Both in-process launch bindings qualify the create-to-resume failure contract
on unchanged bindings: a real nonexistent-interpreter CreateProcessW failure
returns the existing technical start error with no child, a fully released
pending name and the product-rule removal of the unused pending file; a
labelled injected resume failure on the ctypes binding terminates the
suspended child before any resume with zero user CPU, closes every parent-side
handle exactly once and removes the PID-bound file. The C# binding has no real
condition that fails between creation and resume without a product edit; every
intermediate step is best-effort by design, and that limit is stated in the
oracle, never implied away.

`test_windows_public_suspended_object_graph` runs unchanged public Start through a
contained `DEBUG_PROCESS` caller. Its create event holds the public caller before
the original daemon resume, enabling ten exact-parent object classes and zero-CPU
target exclusions with complete initial parameters. The independent record also
includes natural drain exit, canonical bytes, ordinary held-child release and the
output worker's native create/exit events. Every debug-tree process creation and
exit is required, with exact parent links, zero exit codes and only expected
controller/Python/conhost images; no alternate default-terminal host may appear.
The six expected process roles are required, not merely whatever processes happened
to be recorded: the public caller and nested Start controller, actual target and
held Python child, and the two contained conhost processes have their exact parent
links. The unsampled debug stream also closes every initial and secondary thread:
creation events pair with exactly one later thread or process exit, including a
process exit whose final thread is not the initial one. This is complete selected
process and thread graph evidence, not merely staged Toolhelp samples. It remains
public Start source-overlay proof, not installed-release, every-creator, real-WSL
or system-wide native-thread/terminal evidence.

One continuous debug-attached public Start witness now spans creation through a
real WSL nonempty GLIMPSE and Dock render, an already-exercised Cartographer
parse, whole drain with an accepted held child, late finalization and natural
exit 0, with complete process and thread create/exit pairing over the whole
run, expected roles only, GetConsoleProcessList and fresh CONOUT$ failing at
startup, during the render, at drain and at finalization, canonical bytes with
each semantic marker once, and the planted default-flag console child still
caught. The cell takes every input from the environment, with no path baked
in.

`test_windows_public_shim_suspended_object_graph` applies that same public-create
oracle to the unchanged native shim through the existing protocol driver. Ten
sentinels live in the actual shim creator, not the outer driver; the target must
exclude all of them before its original resume. Exact creator parentage, complete
command/environment/venv parity and protocol-only shim stdout join the natural
exit, canonical-byte and output-worker requirements. All eight expected roles are
required: the outer and intermediate drivers, protocol launcher, actual shim
creator, target, held Python child and two contained conhost processes, with the
exact driver→launcher→creator→target→held-child chain. The same complete selected
process and thread graph and default-terminal attribution checks apply here,
without claiming threads outside the attached debug tree or other creators. This
remains selected source-overlay debug evidence, not installed-release, real-WSL,
continuous system-wide descendant/default-terminal or native-thread proof.
`test_windows_public_cim_suspended_object_graph` extends that same oracle to the
 real documented `Win32_Process.Create` CIM route. The provider creates its cmd
 suspended; the existing custody records prove its exact command, birth, image,
 original TID and zero user CPU, initial-parameter installation, first-wrapper
 placement and WSF_VISIBLE-clear station before any public Start work. The
 existing hidden -Debug starter then gives the public Start caller its native
 event stream before the unchanged SameVersion Restart reaches Start. The selected
 attached tree requires the same ten object
 classes, complete initial target parameters, six expected process roles and
 complete process/thread create-exit graphs, canonical bytes and natural drain
 exit. Raw WMI method, suspended-cmd, resume, placement and station-precheck
 records are required independently; a Start-only result cannot be relabelled as
 CIM evidence. This is source-overlay CIM launch proof, not an installed release,
 a full real-WSL workload or a system-wide creator/terminal census.
`test_windows_native_managed_append_fault_liveness` separately checks handled
failed appends, FIFO fences, worker retirement and later raw output through
actual interpreter exit. Its read-only-handle case is a real OS write failure;
ENOSPC and EIO are labelled injected writer dependencies, not proof of a full
volume or a nonblocking disk. Failed payloads are not called recovered bytes.

`tests/test_windows_launch_graph.py::test_windows_native_caller_holds_and_console_plants`
selects separate public Start, native-shim and console-sensitivity cells. The
first two fill both caller-original pipes only after the real daemon exists,
pause an independent file viewer, then require independent HTTP/file progress,
accepted fixture-child completion and the interpreter's natural exit before
releasing either original channel. Actual native object comparisons witness
event, mutex, guard and pipe inheritance in the creator and exclusion at the
target's earliest checkpoint; this is not suspended pre-resume target evidence.
The fixture also records separate root, retained-handler, lastResort, Rich,
warning, asyncio, thread and unraisable diagnostics plus silent policy counts.
The sensitivity cells have healthy output files but real invisible/default-flag
console associations, so both console oracles must reject them. All remain on
the owned non-visible station. A test-only C# helper creates the packaged
PowerShell caller from its existing controller with retained handle custody;
it does not replace public Start or either product daemon binding. These cells
are Windows-loopback/source-overlay proof, not real installed-revision, whole
WSL-workload, continuous descendant or cold-readiness qualification.
Its separate `crt` selection calls the real UCRT and already-loaded legacy
MSVCRT `_write` on both descriptors, retaining invalid-byte partial buffers and
same-file identities without changing either CRT's mode or table. This is not
a static-CRT exclusion or native DLL finalizer witness. The loaded-image import
inventory discloses available console APIs and dynamic lookup; it cannot by
itself prove that no extension executes them.

`tests/test_windows_diagnostic_qualification.py::test_windows_native_diagnostic_matrix`
selects a separate workload on that same contained native-shim graph. It checks
both actual logger copies under the existing resolved INFO and DEBUG settings,
complete authored traceback bodies, retained/library routes, and real private
Windows-loopback HTTP status, session rejection and semantic-error replies.
Exact canonical byte windows, physical LFs, source decisions and both console
primitives remain separate evidence. These are selected diagnostic cases, not
real WSL clients, an installed release, every exception route or full keyed jobs.
Its separate `error-hooks` selection checks complete default thread/unraisable
tracebacks and the existing writer's direct-fd emergency traceback, without
replacing those hooks or replaying the logger/HTTP workload.
The separate `asgi-errors` selection exercises real chained, nested-group and
post-response-start ASGI exceptions, plus private bearer, Accept, media-type,
new-era metadata and JSON-RPC validation failures. Complete exception-object
references, partial-response bytes and policy decisions are checked separately
from both console primitives; these are selected Windows-loopback cases, not
real WSL, all rejection variants or installed-release qualification.
Its separate `session-edges` selection uses the actual private session manager
for session-limit warnings, an explicitly injected stored-principal mismatch,
recovery ping and real idle expiry with a fixture-only one-second idle setting.
Original fields and prior owners are restored. This is not proof of two
independently issued valid credentials, production idle timing or shorter work.
The `asyncio-errors` selection separately runs an actually failing scheduled
callback and an unretrieved Task through the unchanged default loop handler,
checking complete handle/task and exception-object reference bodies rather
than directly calling the handler with a constructed context.

`tests/test_windows_native_finalizer.py::test_windows_native_dll_execution_and_process_detach`
selects the existing contained native-shim graph with a private import-free x64
DLL. Its direct Win32 execution, post-managed-retirement call and actual OS
process-detach entry each append exact large binary buffers and record both
console primitives and same-file identities. The native detach entry has no
Python callback or CRT dependency. This is not private/static-CRT qualification,
an installed release, a continuous descendant census or another real WSL run.

`tests/test_windows_launch_replacement.py::test_windows_native_shim_replacement`
uses the same contained custody rig for actual native shim negotiation and
replacement from its own private venv while `selected.json` deliberately remains
older. Accepted fixture child, finalizer and delivery holds precede natural old
interpreter exit, successor refresh and protocol replies. Both file-byte and
console oracles remain separate. Its two pinned source overlays and borrowed
dependencies are not a real installed-release proof, semantic Cartographer
workload, real WSL client run or integrated cold/GC measurement.

`tests/test_windows_launch_gui.py::test_windows_requested_gui_stub` exercises the
unchanged requested-editor owner with configured-first private GUI-subsystem
stubs for `-g file:line` and `-r file`. The requested windows are allowed only
on the fixture's non-visible station; console primitives, complete child handle
tables and canonical/guard exclusions remain independent requirements. It never
launches an installed editor or changes the handler, product flags or settings.

The HTTP daemon's canonical output is one
`workflowy-mcp-server-<pid>.log` under `WORKFLOWY_LOG_DIR` (default
`%LOCALAPPDATA%\workflowy-mcp\logs`). Fixed launch paths have no daemon console
or mirror: native output appends directly and the managed facade uses one
off-loop writer to the same inherited file. Grep that file for output and the
refresh-counter line. A daemon started by hand outside those launchers with a
console or pipe as stderr sends its managed Python diagnostics to NUL (native
bytes still reach the inherited handle): use the fixed Start, or redirect its
stderr to a regular file, when you need them. Storage failure reports the actual path/error and remains
best-effort, never a start refusal. `LOG_FILE`
does not create a parallel HTTP sink. `WORKFLOWY_FILE_LOGGING=0` does not disable
HTTP capture, but still skips the unchanged startup log-retention sweep.
`system(verb='cache.counters', params={})` reads cumulative cache counters and a
sibling `output` snapshot with process/build identity, source decisions,
HTTP/tool traffic and cached physical-file coverage; compare only one PID and
instance lifetime. It does no file I/O, refresh or writer fence. Known ordinary
successes are counted silently; DEBUG details use the existing resolved log
level, while failures and unknown/native output remain visible. Physical totals
name the observed prefix/as-of and disclose stale/unavailable and unattributed
bytes; independent post-exit readback establishes the final totals. Shim and
explicit stdio protocol stdout remain uncaptured. Output
changes activate only in a new daemon process, never by editing a running one.

The same real-WSL cell accepts `D2_SEMANTIC_QUALIFICATION=1` for nonempty public
GLIMPSE and Dock renders, an actual nested Cartographer parse, and an admitted
fixture child whose render/parse body, finalizer and private delivery finish
during drain. It retains the real-size saved cache, resets, exact interpreter
exits and fresh successor calls, with startup `gc_logs` and refresh durations
reported separately inside the existing cold/replacement stopwatches. Only
extension vocabulary and upstream data are inert; no live tab, account write,
mutating map job or installed release is exercised. Leave
`D2_OUTPUT_QUALIFICATION` unset to avoid repeating its unchanged dump/stress
workload. These sampled process/window and file facts are not a continuous
whole-descendant census or an integrated U03/U08 startup qualification.

## Start when no daemon is running

After the old daemon process has exited, or on first start:

```powershell
& .\scripts\Start-WorkflowyNexusDaemon.ps1
```

This creates the shared base `python.exe` DETACHED, with logical argv
`venv\Scripts\python.exe -I -m workflowy_mcp --transport http`. A child-only
`__PYVENV_LAUNCHER__` preserves the selected venv/package identity. Both outputs
append straight to one file named for the actual interpreter PID before it is
resumed, with no console or capture process. Start prints that PID, actual log
path and selected commit. It uses neither uv nor Git,
and works without Git on PATH or GitHub reachable. Python isolated mode keeps
the calling directory, user site and `PYTHONPATH` out of the installation.
API-key/config precedence remains parameter (`-ApiKey`, `-NexusConfig`),
environment, then the Claude Desktop `workflowy` env block. There is no source
fallback in start: `-Source` belongs only to update.

The script returns once the listener answers, or exits 1 with the child's exit
code in its error if the child exits before readiness. There is no new startup
deadline. An already-answering listener is left alone, not replaced; this case
does not claim that listener runs the selected SHA. `-DryRun` reports the
selection without spawning. HTTP port/dial-host environment settings still
apply (defaults 8766 / 127.0.0.1). The daemon starts its broker as usual.

The broker binds `WORKFLOWY_BROKER_HOST` on `WORKFLOWY_BROKER_PORT` (defaults
127.0.0.1 / 8765). A WSL client, such as the Manager App's refresh-activity
read, reaches it only beyond loopback, so this machine sets the Windows
User-scope variable `WORKFLOWY_BROKER_HOST=0.0.0.0` in PowerShell:

```powershell
[Environment]::SetEnvironmentVariable('WORKFLOWY_BROKER_HOST','0.0.0.0','User')
```

The daemon and the broker it starts inherit that variable. Local clients still dial 127.0.0.1
(`WORKFLOWY_BROKER_DIAL_HOST` overrides), and the broker token still guards
every request. A running broker keeps its bind across warm restarts: after
changing it, replace that broker by its exact PID.

When no broker is listening, the daemon starts the same broker interpreter
independently with Windows `CREATE_NO_WINDOW` and all three standard streams on
DEVNULL. The parent opens no broker log and passes no daemon log handle; the
broker initializes its own Python diagnostic owner. The listener winner alone
activates `glimpse-broker.log`, while a losing/failed starter keeps its prefix
in `workflowy-mcp-server-<its PID>.log`. There is no auto-launched mirror.
An existing broker is reused and survives daemon replacement. This code takes
effect at the broker's next natural/new start: installation does not restart
the old broker, remove its old blank window, or repair its old log retroactively.

The broker can advance an untargeted, `tab_optional` configuration read
(`get_extension_settings` or `get_slice_group_config`) to another registered
endpoint only after definite non-delivery: a failed socket send or the selected
service worker's correlated `unknown_endpoint` reply. The existing resolver's
choice, including the default, is first; each initial candidate is tried at most
once with a distinct wire request ID. Explicit targets, writes, timeouts and
ordinary handler errors never take this path. No settings source, visibility
rule or workspace admission policy changes. This broker-only repair needs the
attended new broker process described above, not an extension reload.

On daemon startup, the existing diagnostic GC also covers configured and
historical runtime roots, including legacy F12 traces and retired explorer
debug files. It is best-effort, preserves live/protected work and durable
failed/warning evidence, and adds no readiness refusal or periodic log sweep.
An oversized broker log rolls into a uniquely named retained generation rather
than being truncated. `WORKFLOWY_FILE_LOGGING=0` deliberately skips this GC.
This source behavior activates only with the selected new process; it does not
clean files in the currently running deployment retroactively.

**Start does not drain anything.** Use the restart command above for a planned
replacement. Ctrl+C in a controller, a crash and forced termination are not the
planned-drain protocol; MCP sessions/SSE state are not persisted across it.

## Read selection and roll back

```powershell
& .\scripts\Get-WorkflowyNexusDeployment.ps1 -AsJson
& .\scripts\Update-WorkflowyNexus.ps1 -Revision <previously-installed-full-sha>
```

The accessor prints JSON only on stdout; exit 0 means read, 1 means an error.
`<root>\selected.json` is the same script-readable schema (version 1): `commit`,
`environment_path`, `interpreter`, `shim_executable`, `python_runtime_path`,
`python_version`, `requirements_lock`, `requirements_sha256`, installation and
selection timestamps. It contains no API key or source credentials. Update and
start also exit 0 on success, 1 on error. Rollback to a completed installation
needs neither uv, Git nor network and also realigns host entries. No process is
stopped or restarted by selection. Verify the eventual daemon's
`system.ping.package_commit` against **selected.commit**, not today's moving
`origin/main`.

## Shim launch sources

Update aligns eligible native-Windows stdio entries to the selected
`workflowy-mcp-shim.exe`, removing uvx/Git launch args and retaining the env,
server key, type and unrelated settings. It reads/plans all JSON before writing,
replaces each file atomically and publishes `selected.json` last; an ordinary
write failure restores files already changed. It does not restart a host.

Discovered local sources:

- `%APPDATA%\Claude\claude_desktop_config.json` (`mcpServers`).
- `%USERPROFILE%\.claude.json` (root and per-project `mcpServers`).
- `%USERPROFILE%\.mcp.json`.
- A legacy TypingMind `mcp_servers_cache.json` beside the NEXUS config named by
  Desktop's `WORKFLOWY_NEXUS_CONFIG` (when present).
- Additional local JSON hosts passed via `-ShimConfigPath <path1>,<path2>`;
  `mcpServers` and VS Code-style `servers` containers are supported.

`-DesktopConfigPath` redirects Desktop discovery/settings for testing or a
nondefault profile. HTTP/SSE/remote entries, WSL/shell wrappers and deliberate
full-server transports are not rewritten. OpenCode and the headless Claude host
use direct HTTP, so have no eligible shim command to align. Windows Claude Code
permissions/settings are not launch sources; the `workflowy` server id stays
unchanged. No Codex config was present in the inspected Windows profile.

**Legacy TypingMind has another source:** its web-app-saved server list is sent
to the connector on `/start` and can replace the local boot-cache entry. It is
not a local JSON file this updater can edit. Align that saved Workflowy entry to
the same selected executable if using the legacy connector; a cache rewrite
alone does not align that later launch. The reboot wrapper's
`npx @typingmind/mcp <token>` command does not contain a Workflowy executable
itself. No web-app config or connector code is changed by these scripts.

## Cache repair is separate

`Clear-WorkflowyNexusCache.ps1` is optional repair of old uvx cache entries, not
an install/update prerequisite. Its existing in-use preflight still applies to
those archives. It does not sweep the selected deployment, and deleting or
pruning uv's ordinary cache cannot move the selected code/dependencies. Do not
delete a deployment directory you want to start or select again.
