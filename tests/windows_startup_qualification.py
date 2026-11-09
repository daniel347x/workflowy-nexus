"""Test-only U08 seeds around the unchanged, installed lifespan GC call.

No collector is invoked here as a substitute for startup. The real lifespan
calls the delegating observer, which seeds only run-private paths, records the
actual call stack, delegates the original owner and compares exact bytes. Native
sharing and directory ACL faults are separate from the injected current-head
and loop-memory protection states. All fixture overhead stays inside L7.

The breadth suite adds three native modes never run at these premises: an
absent central log root beside a denied CONFIGURED jobs root, denial of the
configured refresh and explorer roots, and the DF-03 opt-out carrying durable
evidence, each seeded with producer/lifetime, Markdown/bulk job-log and
cutoff-boundary rows.
"""
from __future__ import annotations

import hashlib
import inspect
import json
import os
from pathlib import Path
import time


MODES = {
    'provider': {'old': 'configured-clean', 'same-version': 'configured-durable', 'successor': 'configured-busy'},
    'exceptions': {'old': 'missing-central', 'same-version': 'flag-zero', 'successor': 'unreadable-root'},
    'faults': {'old': 'unreadable-root', 'same-version': 'configured-clean', 'successor': 'configured-durable'},
    # Lane B breadth: absent central log dir beside a denied CONFIGURED jobs
    # root, denial of the configured refresh and explorer roots, and the
    # DF-03 opt-out carrying durable evidence. Delivered provider/faults
    # suites stay byte-identical; these three modes are new cells only.
    'breadth': {'old': 'absent-denied', 'same-version': 'denied-refresh-explorer', 'successor': 'df03-durable'},
}

# Modes whose WORKFLOWY_LOG_DIR points at a root that must stay absent, and
# modes whose WORKFLOWY_FILE_LOGGING=0 keeps DF-03's early return observable.
ABSENT_CENTRAL_MODES = frozenset({'missing-central', 'absent-denied'})
DF03_MODES = frozenset({'flag-zero', 'df03-durable'})
BREADTH_MODES = frozenset({'absent-denied', 'denied-refresh-explorer', 'df03-durable'})


def write_json(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(path.suffix + '.tmp')
    temporary.write_text(json.dumps(value, indent=2), encoding='utf-8')
    temporary.replace(path)


def fingerprint(path):
    data = path.read_bytes()
    return {'bytes': len(data), 'physical_lfs': data.count(b'\n'), 'sha256': hashlib.sha256(data).hexdigest()}


def configure(lane):
    """Select only this daemon's test environment before lifespan reloads config."""
    suite = os.environ['D2_STARTUP_QUALIFICATION']
    phase = os.environ['NEXUS_FIXTURE_PHASE']
    mode = MODES[suite][phase]
    # A suite keeps one lifecycle/jobs root for its entire restart chain.
    # Switching that root between interpreters would strand the real drained
    # marker and omit the successor's protected refresh. Different precedence
    # cases therefore belong to different actual native chains.
    if suite in {'provider', 'faults', 'breadth'}:
        os.environ.pop('WORKFLOWY_MCP_TEST_RUNTIME_DIR', None)
    if mode in ABSENT_CENTRAL_MODES:
        # Capture has already adopted its real launcher file. This *separate*
        # root-absence fixture changes discovery only, never capture handles.
        os.environ['WORKFLOWY_LOG_DIR'] = str(lane / 'absent-central')
    if mode in DF03_MODES:
        os.environ['WORKFLOWY_FILE_LOGGING'] = '0'
    return mode


def locked_file(path):
    """A real Windows read handle denies DELETE, without a monkeypatched unlink."""
    import ctypes
    from ctypes import wintypes
    kernel = ctypes.WinDLL('kernel32', use_last_error=True)
    kernel.CreateFileW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD,
                                  ctypes.c_void_p, wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE]
    kernel.CreateFileW.restype = wintypes.HANDLE
    kernel.DeleteFileW.argtypes = [wintypes.LPCWSTR]
    kernel.CloseHandle.argtypes = [wintypes.HANDLE]
    handle = kernel.CreateFileW(str(path), 0x80000000, 3, None, 3, 0x80, None)
    if handle in (None, ctypes.c_void_p(-1).value):
        raise ctypes.WinError(ctypes.get_last_error())
    ctypes.set_last_error(0)
    deleted = bool(kernel.DeleteFileW(str(path)))
    error = ctypes.get_last_error()
    assert not deleted and error == 32, 'native live-file fault did not deny deletion'
    return lambda: kernel.CloseHandle(handle), {'handle': handle, 'owner_pid': os.getpid(),
        'desired_access': 0x80000000, 'share_mode': 3, 'delete_succeeded': deleted, 'delete_winerror': error}


def unreadable_directory(path):
    """Deny FILE_LIST_DIRECTORY on one owned directory, retaining its exact DACL."""
    import ntsecuritycon
    import win32security
    path.mkdir(parents=True, exist_ok=True)
    info = win32security.DACL_SECURITY_INFORMATION
    descriptor = win32security.GetNamedSecurityInfo(str(path), win32security.SE_FILE_OBJECT, info)
    original = descriptor.GetSecurityDescriptorDacl()
    original_sddl = win32security.ConvertSecurityDescriptorToStringSecurityDescriptor(
        descriptor, win32security.SDDL_REVISION_1, info)
    first_ace = original_sddl.index('(')
    denied_sddl = original_sddl[:first_ace] + '(D;;0x1;;;WD)' + original_sddl[first_ace:]
    denied = win32security.ConvertStringSecurityDescriptorToSecurityDescriptor(
        denied_sddl, win32security.SDDL_REVISION_1).GetSecurityDescriptorDacl()
    win32security.SetNamedSecurityInfo(str(path), win32security.SE_FILE_OBJECT, info, None, None, denied, None)

    def restore():
        win32security.SetNamedSecurityInfo(str(path), win32security.SE_FILE_OBJECT, info,
                                          None, None, original, None)

    try:
        try:
            os.listdir(path)
        except PermissionError as error:
            return restore, {'path': str(path), 'list_winerror': error.winerror,
                'denied_access': ntsecuritycon.FILE_LIST_DIRECTORY,
                'original_dacl_sddl': original_sddl, 'fixture_dacl_sddl': denied_sddl}
        raise AssertionError('native directory ACL fault did not deny enumeration')
    except BaseException:
        restore()
        raise


class StartupProbe:
    """One process-local fixture, never a new collector or a startup controller."""

    def __init__(self, server, lane, mode):
        self.server, self.lane, self.mode = server, lane, mode
        self.home = lane / 'startup-evidence' / str(os.getpid())
        self.rows, self.restores, self.lock_facts, self.acl_facts = [], [], [], []
        self.rollovers, self.collector_calls, self.races = [], [], []
        self.old = time.time() - 30 * 86400
        self.young = time.time() - 60
        self.roots = None

    def seed(self, path, *, keep=False, young=False, policy='retired diagnostic', data=None, existing=False, stamp=None):
        path = Path(path)
        assert path.is_relative_to(self.lane), 'startup fixture escaped its private lane'
        if not existing:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(data if data is not None else ('U08 startup evidence ' + str(path.relative_to(self.lane)) + '\n').encode())
        if stamp is None:
            stamp = self.young if young else self.old
        os.utime(path, (stamp, stamp))
        before = fingerprint(path)
        number = len(self.rows)
        saved = self.home / 'before' / f'{number:04}.bin'
        saved.parent.mkdir(parents=True, exist_ok=True)
        saved.write_bytes(path.read_bytes())
        row = {'path': str(path), 'policy': policy, 'expected_exists': keep or self.mode in DF03_MODES,
               'before': before, 'expected_after': before, 'before_copy': str(saved), 'mtime': stamp}
        self.rows.append(row)
        return row

    def job(self, base, jid, status, *, keep, corrupt=False, job_type='CARTO_REFRESH'):
        path = base / ('20260101-000000_' + jid + '.json')
        record = {'id': jid, 'type': job_type, 'status': status,
                  'created_at': '2026-01-01T00:00:00', 'updated_at': '2026-01-01T00:00:00',
                  'logs_path': str(path.with_suffix('.log')), 'cache_refresh_required': False}
        data = b'{ broken fixture head' if corrupt else json.dumps(record).encode()
        row = self.seed(path, keep=keep, policy='current job head: ' + status, data=data)
        log_policy = ('declared job log: ' + status if job_type == 'CARTO_REFRESH'
                      else 'declared ' + job_type + ' log: ' + status)
        self.seed(path.with_suffix('.log'), keep=keep, policy=log_policy)
        self.seed(path.with_suffix('') / 'result.json', keep=keep, policy='durable job result: ' + status)
        terminal = status in {'completed', 'cancelled', 'failed', 'completed_with_warnings'}
        self.seed(path.with_suffix('') / 'source.json', keep=keep, policy='durable job source: ' + status)
        self.seed(path.with_suffix('') / 'semantic.weave_journal.json', keep=keep, policy='durable semantic journal: ' + status)
        self.seed(path.with_suffix('') / 'file_refresh' / 'weave.reconcile_debug.log',
                  keep=keep and not terminal, policy='job diagnostic: ' + status)
        return path, record, row

    def seed_producer_lifetime_rows(self, base):
        """Per-PID producer rows whose lifetime rule differs by name and age.

        Broker-loser failure logs, stale/young pending name-bind leftovers and
        PID-reuse collision files use the §5.12 central 7-day rule; the
        boundary pair pins the cutoff itself; the POSIX-only redirect name is
        an inventory disposition that is never swept on Windows.
        """
        self.seed(base / 'workflowy-mcp-server-777000.log',
                  policy='aged broker-loser/failure per-PID log ages out (7-day rule)')
        self.seed(base / 'workflowy-mcp-server-777001.log', keep=True, young=True,
                  policy='young broker-loser/failure per-PID log stays')
        self.seed(base / 'workflowy-mcp-server-pending-b157aged.log.tmp',
                  policy='stale pending name-bind leftover ages out')
        self.seed(base / 'workflowy-mcp-server-pending-b157young.log.tmp', keep=True, young=True,
                  policy='young pending name-bind leftover stays')
        self.seed(base / 'workflowy-mcp-server-321.closed-20200101T000000Z-b157aged.log',
                  policy='aged PID-reuse collision file ages out')
        self.seed(base / 'workflowy-mcp-server-321.closed-20261109T000000Z-b157young.log', keep=True, young=True,
                  policy='young PID-reuse collision file stays')
        self.seed(base / 'workflowy-mcp-server-800001.log',
                  policy='central per-PID log just beyond the 7-day boundary ages out',
                  stamp=time.time() - 8 * 86400)
        self.seed(base / 'workflowy-mcp-server-800002.log', keep=True,
                  policy='central per-PID log just inside the 7-day boundary stays',
                  stamp=time.time() - 6.9 * 86400)
        self.seed(base / 'workflowy-mcp-daemon.log', keep=True,
                  policy='POSIX-only redirect path; Windows startup inventory disposition, never swept')

    def seed_boundary_rows(self, base):
        """Diagnostics straddling the 3600-second diagnostic-age cutoff."""
        self.seed(base / 'boundary3700.reconcile_debug.log',
                  policy='diagnostic just beyond the 3600 s cutoff ages out',
                  stamp=time.time() - 3700)
        self.seed(base / 'boundary3500.reconcile_debug.log', keep=True,
                  policy='diagnostic just inside the 3600 s cutoff stays',
                  stamp=time.time() - 3500)

    # @beacon[
    #   id=windows-startup-qualification@seed,
    #   slice_labels=nexus-loading-flow,mci-harness,
    #   kind=ast,
    #   comment=Seeds exact configured historical and jobs-override roots with aged young live terminal durable busy and caller-preserved paths; native sharing and ACL faults plus separately labelled current-head and loop-memory inputs keep independent-root policy observable; breadth modes add producer/lifetime cutoff and Markdown/bulk job-log rows and pin shared legacy diagnostics beside denied configured refresh explorer and jobs-root placements.,
    # ]
    def prepare(self):
        from workflowy_mcp import broker_protocol as bp, config
        roots = self.roots = bp._diagnostic_path_roots()
        busy = self.mode in {'override-busy', 'configured-busy', 'unreadable-root'}
        durable = self.mode in {'override-durable', 'configured-durable'} or self.mode in BREADTH_MODES
        self.home.mkdir(parents=True, exist_ok=True)
        self.settings = {'jobs_override': os.environ.get('WORKFLOWY_MCP_TEST_RUNTIME_DIR'),
            'configured_jobs': config.get_server_config().paths.cartographer_jobs_dir,
            'configured_refresh': config.get_server_config().paths.cartographer_file_refresh_dir,
            'file_logging': bp.file_logging_enabled(), 'roots': roots,
            'absent_central_before': not Path(roots['logs'][0]).exists()}
        for root in roots['logs']:
            if self.mode in ABSENT_CENTRAL_MODES and root == roots['logs'][0]:
                continue
            base = Path(root)
            for name in ('etch_debug.log', 'reconcile_debug.log.5', 'nexus_debug.log.2'):
                self.seed(base / name, keep=busy)
            self.seed(base / 'etch_debug.log.1', keep=True, young=True, policy='young retired diagnostic')
            for name in ('workflowy-mcp-server-123.log',
                         'workflowy-mcp-server-123.closed-20261106T000000Z-deadbeef.log',
                         'workflowy-mcp-server-pending-deadbeef.log.tmp',
                         'glimpse-broker.20261106T000000Z-deadbeef.log'):
                self.seed(base / name, policy='aged central generation')
            self.seed(base / 'workflowy-mcp-server-456.log', keep=True, young=True, policy='young central generation')
            live = base / 'workflowy-mcp-server-789.log'
            self.seed(live, keep=True, policy='native read-lifetime denies DELETE')
            close, facts = locked_file(live)
            self.restores.append(close)
            self.lock_facts.append({'path': str(live), **facts})
            self.seed(base / 'caller.reconcile_debug.log', keep=True, policy='arbitrary caller log is not a retired global')
            if self.mode in BREADTH_MODES:
                self.seed_producer_lifetime_rows(base)
            canonical = base / 'glimpse-broker.log'
            payload = b'U08 existing broker error before rollover\n' * 130000
            canonical.parent.mkdir(parents=True, exist_ok=True)
            canonical.write_bytes(payload)
            saved = self.home / ('broker-before-' + str(len(self.rollovers)) + '.bin')
            saved.write_bytes(payload)
            self.rollovers.append({'path': str(canonical), 'before': fingerprint(canonical),
                'before_copy': str(saved), 'previous_generations': [str(p) for p in base.glob('glimpse-broker.*.log')]})
        # The serving PID's real launcher-created canonical file is kept even
        # after its mtime is aged. Its contents may legitimately grow during GC.
        from workflowy_mcp.daemon_output import current_output_owner
        owner = current_output_owner()
        capture_before = Path(owner.path).read_bytes()
        saved_capture = self.home / 'capture-prefix-before.bin'
        saved_capture.write_bytes(capture_before)
        self.current_capture = {'path': str(owner.path), 'before': fingerprint(saved_capture),
                                'before_copy': str(saved_capture)}
        os.utime(owner.path, (self.old, self.old))
        for root in roots['jobs']:
            base = Path(root)
            for status in ('completed', 'cancelled'):
                self.job(base, 'u08-' + status, status, keep=False)
            if durable:
                for status in ('failed', 'completed_with_warnings'):
                    self.job(base, 'u08-' + status, status, keep=True)
            if self.mode in BREADTH_MODES:
                # The table explicitly includes Markdown and bulk job logs,
                # not only the generic CARTO_REFRESH shape.
                for job_type in ('CARTO_MARKDOWN_GENERATE', 'CARTO_BULK_APPLY'):
                    self.job(base, 'u08-' + job_type.lower() + '-completed', 'completed',
                             keep=False, job_type=job_type)
                    self.job(base, 'u08-' + job_type.lower() + '-warning', 'completed_with_warnings',
                             keep=True, job_type=job_type)
            if busy and self.mode != 'unreadable-root':
                for status in ('running', 'cancelling', 'future', ''):
                    self.job(base, 'u08-busy-' + (status or 'blank'), status, keep=True)
                self.job(base, 'u08-corrupt', 'corrupt', keep=True, corrupt=True)
            for name in ('reconcile_debug.log', 'weave/run.etch_debug.log',
                         '20260101_file_refresh_a_source.py.json',
                         '20260101_file_refresh_a_source.py.weave_journal.json'):
                source = name.endswith('.json')
                self.seed(base / 'file_refresh' / name, keep=busy or (durable and source))
            self.seed(base / 'orphan/file_refresh/nested/run.reconcile_debug.log')
            self.seed(base / 'orphan/file_refresh/run.etch_debug.log.1')
            self.seed(base / 'orphan/file_refresh/young.reconcile_debug.log', keep=True, young=True)
            if self.mode == 'denied-refresh-explorer':
                # The denied standalone root must not stop the readable legacy
                # jobs_root/file_refresh destination from aging its own rows.
                self.seed_boundary_rows(base / 'file_refresh')
            for name in ('file_refresh/delivery.json', 'file_refresh/delivery.md',
                         'file_refresh/delivery.original.json', 'file_refresh/delivery.original.md',
                         'file_refresh/files.jsonl', 'file_refresh/nodes.jsonl',
                         'file_refresh/requested-archive.json', 'orphan/semantic.weave_journal.json',
                         '.invocations/u08/receipt.json', '.generic-jobs/u08.json'):
                self.seed(base / name, keep=True, policy='caller delivery, semantic state or retained receipt')
        for root in roots['refresh']:
            for name in ('reconcile_debug.log', 'stray.etch_debug.log', 'weave/run.reconcile_debug.log.1',
                         '20260101_file_refresh_a_source.py.json',
                         '20260101_file_refresh_a_source.py.weave_journal.json'):
                self.seed(Path(root) / name, keep=busy or (durable and name.endswith('.json')))
            self.seed(Path(root) / 'young.reconcile_debug.log', keep=True, young=True)
            self.seed(Path(root) / 'notes.md', keep=True, policy='caller Markdown')
            if self.mode in BREADTH_MODES:
                self.seed_boundary_rows(Path(root))
        for root in roots['explorer']:
            for name in ('glimpse.md', 'glimpse_full.md', 'scry.md', 'uuid_explorer.md'):
                self.seed(Path(root) / name, keep=busy, policy='named retired explorer diagnostic')
            self.seed(Path(root) / 'requested.md', keep=True, policy='caller Markdown, not explorer diagnostic')
        configured = Path(self.settings['configured_jobs'])
        if self.settings['jobs_override']:
            self.seed(configured / 'file_refresh/reconcile_debug.log', keep=True,
                      policy='jobs-only test override excludes configured jobs root')
        if self.mode in {'override-busy', 'configured-busy'}:
            from workflowy_mcp.carto_job_runtime import CartoFinalObligation
            protected, _, _ = self.job(Path(roots['jobs'][0]), 'u08-protected', 'completed', keep=True)
            # This is a labelled memory-state injection, not a real job claim.
            # Actual _carto_gc_protection and _carto_gc_paths consume it unchanged.
            obligation = CartoFinalObligation('u08-protected', str(protected), 'fixture-incarnation',
                                              'private-fixture-account', state='pending')
            self.server._carto_final_obligations[obligation.job_id] = obligation
            self.restores.append(lambda: self.server._carto_final_obligations.pop(obligation.job_id))
            path_protected, body, row = self.job(Path(roots['jobs'][0]), 'u08-path-protected', 'completed', keep=True)
            path_obligation = CartoFinalObligation('u08-live-owner', str(path_protected), 'fixture-path-incarnation',
                                                   'private-fixture-account', state='reserved')
            self.server._carto_final_obligations[path_obligation.job_id] = path_obligation
            self.restores.append(lambda: self.server._carto_final_obligations.pop(path_obligation.job_id))
            path, body, row = self.job(Path(roots['jobs'][0]), 'u08-current', 'completed', keep=True)
            self.current_head = (path, body, row)
            for seeded in self.rows:
                if any(Path(seeded['path']).is_relative_to(head.with_suffix(''))
                       for head in (protected, path_protected, path)):
                    seeded['expected_exists'] = True
        if self.mode == 'unreadable-root':
            denied = Path(roots['jobs'][-1])
            close, facts = unreadable_directory(denied)
            self.restores.append(close)
            self.acl_facts.append(facts)
            # An unreadable root pins shared diagnostics, but the independent
            # first root's orphan diagnostics still age out.
            for row in self.rows:
                if Path(row['path']).is_relative_to(denied):
                    row['expected_exists'] = True
            close, facts = unreadable_directory(Path(roots['logs'][-1]))
            self.restores.append(close)
            self.acl_facts.append(facts)
            for row in self.rows:
                if Path(row['path']).is_relative_to(Path(roots['logs'][-1])):
                    row['expected_exists'] = True
        if self.mode == 'absent-denied':
            # Denying the CONFIGURED jobs root leaves central per-PID aging
            # progressing (unflipped rows below prove that), while the
            # unreadable inventory pins every shared destination.
            denied = Path(roots['jobs'][0])
            close, facts = unreadable_directory(denied)
            self.restores.append(close)
            self.acl_facts.append(facts)
            shared_names = {'etch_debug', 'reconcile_debug', 'nexus_debug'}
            shared_legacy_roots = [Path(root) / 'file_refresh' for root in roots['jobs']]
            for row in self.rows:
                path = Path(row['path'])
                if path.is_relative_to(denied):
                    row['expected_exists'] = True
                elif any(path.is_relative_to(shared) and bp._retired_debug_name(path.name)
                         for shared in shared_legacy_roots):
                    # The denied inventory pins shared legacy destinations too;
                    # independent orphan traces still age out.
                    row['expected_exists'] = True
                elif any(path.is_relative_to(Path(root)) for root in roots['refresh']):
                    row['expected_exists'] = True
                elif any(path.is_relative_to(Path(root)) for root in roots['explorer']):
                    row['expected_exists'] = True
                elif (any(path.is_relative_to(Path(root)) for root in roots['logs'])
                        and path.name.split('.log')[0] in shared_names):
                    # Mirrors gc_logs' shared log-root arm: only the exact
                    # retired global names are pinned, exactly as gated.
                    row['expected_exists'] = True
        if self.mode == 'denied-refresh-explorer':
            for denied_root in (Path(roots['refresh'][0]), Path(roots['explorer'][0])):
                close, facts = unreadable_directory(denied_root)
                self.restores.append(close)
                self.acl_facts.append(facts)
                for row in self.rows:
                    if Path(row['path']).is_relative_to(denied_root):
                        row['expected_exists'] = True
        self.state_files = []
        runtime = Path(config._portable_state_home()) / 'workflowy-mcp'
        for directory in ('nodes_export_cache', 'coherence'):
            for path in sorted((runtime / directory).rglob('*')):
                if path.is_file():
                    self.state_files.append({'path': str(path), 'before': fingerprint(path)})
        write_json(self.home / 'before.json', {'mode': self.mode, 'settings': self.settings,
            'rows': self.rows, 'rollovers': self.rollovers, 'locks': self.lock_facts,
            'acl_faults': self.acl_facts, 'state_files': self.state_files})

    def observe_candidates(self, original, base):
        result = original(base)
        if self.mode in {'override-busy', 'configured-busy'} and not self.races and str(base) == self.roots['jobs'][0]:
            path, body, row = self.current_head
            body['status'] = 'running'
            path.write_text(json.dumps(body), encoding='utf-8')
            row['expected_after'] = fingerprint(path)
            new = Path(base) / '20260101-000000_u08-new-current.json'
            data = json.dumps({**body, 'id': 'u08-new-current', 'status': 'future_active_status'}).encode()
            self.seed(new, keep=True, policy='new current head after enumeration', data=data)
            self.races.append({'kind': 'saved enumeration followed by actual current-head file writes',
                'stale_terminal_path': str(path), 'current_status': 'running', 'new_path': str(new)})
        return result

    def observe_collector(self, original, *args, **kwargs):
        row = {'base': str(args[0]), 'startup_legacy_diagnostics': kwargs.get('startup_legacy_diagnostics', False),
               'protected_ids': sorted(kwargs.get('protected_ids', ())),
               'protected_paths': sorted(kwargs.get('protected_paths', ())), 'started_qpc': time.perf_counter()}
        self.collector_calls.append(row)
        try:
            return original(*args, **kwargs)
        finally:
            row['completed_qpc'] = time.perf_counter()

    # @beacon[
    #   id=windows-startup-qualification@observe,
    #   slice_labels=nexus-loading-flow,mci-harness,
    #   kind=ast,
    #   comment=Delegates the original installed gc_logs only from unchanged lifespan and records exact before after paths hashes native faults current-head inputs and scan cost; restores every fixture seam before normal startup work continues.,
    # ]
    def run(self, original, args, kwargs):
        stack = [{'function': frame.function, 'file': frame.filename, 'line': frame.lineno}
                 for frame in inspect.stack()]
        assert any(frame['function'] == 'lifespan' for frame in stack), 'helper-only call cannot qualify startup'
        before = time.perf_counter()
        read, collector = self.server._read_carto_history_candidates, self.server._gc_carto_jobs
        error = None
        try:
            self.prepare()
            self.server._read_carto_history_candidates = lambda base: self.observe_candidates(read, base)
            self.server._gc_carto_jobs = lambda *a, **k: self.observe_collector(collector, *a, **k)
            gc_start = time.perf_counter()
            try:
                result = original(*args, **kwargs)
            finally:
                gc_end = time.perf_counter()
        except BaseException as exc:
            error = repr(exc)
            raise
        finally:
            self.server._read_carto_history_candidates, self.server._gc_carto_jobs = read, collector
            for restore in reversed(self.restores):
                restore()
            if error:
                write_json(self.home / 'fixture-error.json', {'error': error, 'rows': self.rows})
        for row in self.rows:
            path = Path(row['path'])
            row['actual_exists'] = path.exists()
            row['actual_after'] = fingerprint(path) if path.is_file() else None
        for row in self.rollovers:
            canonical = Path(row['path'])
            row['canonical_after'] = fingerprint(canonical) if canonical.exists() else None
            row['new_generations'] = [{'path': str(p), **fingerprint(p)} for p in canonical.parent.glob('glimpse-broker.*.log')
                                      if str(p) not in row['previous_generations']]
        for row in self.state_files:
            row['after'] = fingerprint(Path(row['path']))
        capture_path = Path(self.current_capture['path'])
        self.current_capture['after'] = fingerprint(capture_path)
        with capture_path.open('rb') as stream:
            self.current_capture['prefix_after_sha256'] = hashlib.sha256(
                stream.read(self.current_capture['before']['bytes'])).hexdigest()
        record = {'schema': 1, 'pid': os.getpid(), 'mode': self.mode, 'phase': os.environ['NEXUS_FIXTURE_PHASE'],
            'owner': original.__module__ + '.' + original.__qualname__, 'stack': stack,
            'settings': self.settings, 'rows': self.rows, 'rollovers': self.rollovers,
            'locks': self.lock_facts, 'acl_faults': self.acl_facts, 'races': self.races,
            'collector_calls': self.collector_calls, 'state_files': self.state_files,
            'current_capture': self.current_capture, 'fixture_started_qpc': before,
            'gc_started_qpc': gc_start, 'gc_completed_qpc': gc_end, 'gc_duration_s': gc_end - gc_start,
            'fixture_completed_qpc': time.perf_counter(),
            'absent_central_after': not Path(self.roots['logs'][0]).exists(),
            'injections': ['fixture file contents and ages', 'loop-memory protection and current-head race where selected'],
            'native_faults': 'real Windows sharing and directory ACL; no filesystem method replacement'}
        write_json(self.home / 'result.json', record)
        verify(record)
        return result


# @beacon[
#   id=windows-startup-qualification@verify,
#   slice_labels=nexus-loading-flow,mci-harness,
#   kind=ast,
#   comment=Checks exact expected removals and unchanged keeps plus unique lossless broker generations real lifespan stack scope protection faults and state bytes; DF-03 modes are an explicit no-GC exception with the launcher capture still active and durable rows retained; breadth modes also require progressing central or boundary aging actual ACL faults and clean Markdown/bulk log removal with durable evidence preserved.,
# ]
def verify(record):
    assert record['owner'] == 'workflowy_mcp.broker_protocol.gc_logs'
    assert any(frame['function'] == 'lifespan' for frame in record['stack']), 'missing real lifespan caller'
    assert record['gc_duration_s'] >= 0
    assert record['rows'], 'empty startup seed inventory'
    for row in record['rows']:
        assert row['actual_exists'] == row['expected_exists'], 'startup path disposition: ' + row['path']
        if row['expected_exists']:
            assert row['actual_after'] == row['expected_after'], 'startup kept bytes: ' + row['path']
    assert all(row['before'] == row['after'] for row in record['state_files']), 'startup changed semantic snapshot/coherence bytes'
    assert record['current_capture']['after']['bytes'] >= record['current_capture']['before']['bytes'] > 0
    assert record['current_capture']['prefix_after_sha256'] == record['current_capture']['before']['sha256'], 'current canonical capture was truncated or overwritten'
    assert all(row['delete_winerror'] == 32 and not row['delete_succeeded'] for row in record['locks'])
    mode = record['mode']
    if mode in DF03_MODES:
        assert not record['settings']['file_logging'] and not record['collector_calls'], 'flag-zero did not return early'
        if mode == 'df03-durable':
            assert any('durable' in row['policy'] and row['actual_exists'] for row in record['rows']), \
                'DF-03 opt-out must still carry its durable-evidence exception rows'
    else:
        assert record['settings']['file_logging']
        assert record['collector_calls'] and all(row['startup_legacy_diagnostics'] for row in record['collector_calls'])
    for row in record['rollovers']:
        if mode in DF03_MODES:
            assert row['canonical_after'] == row['before'] and not row['new_generations'], 'exception broker bytes changed'
        else:
            assert row['canonical_after'] is None and len(row['new_generations']) == 1, 'broker rollover is not a unique rename'
            assert {key: row['new_generations'][0][key] for key in row['before']} == row['before'], 'broker rollover discarded bytes'
    if mode in ABSENT_CENTRAL_MODES:
        assert record['settings']['absent_central_before'] and record['absent_central_after'], 'missing central root was created'
    if mode == 'unreadable-root':
        assert len(record['acl_faults']) == 2 and all(row['list_winerror'] == 5 for row in record['acl_faults'])
    if mode == 'absent-denied':
        assert len(record['acl_faults']) == 1 and all(row['list_winerror'] == 5 for row in record['acl_faults']), \
            'denied CONFIGURED jobs root needs its actual ACL fault'
        assert any('just beyond the 7-day boundary' in row['policy'] and not row['actual_exists'] for row in record['rows']), \
            'central aging must still progress while shared diagnostics are pinned'
        assert any(row['policy'] == 'aged broker-loser/failure per-PID log ages out (7-day rule)' and not row['actual_exists']
                   for row in record['rows']), 'per-PID aging must still remove aged producer rows under pinning'
    if mode in BREADTH_MODES:
        for job_type in ('CARTO_MARKDOWN_GENERATE', 'CARTO_BULK_APPLY'):
            assert any(row['policy'].startswith('declared ' + job_type + ' log:') for row in record['rows']), \
                'missing Markdown/bulk startup log inventory: ' + job_type
    if mode == 'denied-refresh-explorer':
        assert len(record['acl_faults']) == 2 and all(row['list_winerror'] == 5 for row in record['acl_faults']), \
            'denied refresh and explorer roots need their actual ACL faults'
        assert any('just beyond the 3600 s cutoff' in row['policy'] and not row['actual_exists'] for row in record['rows']), \
            'readable standalone or legacy refresh roots must still age their boundary diagnostics'
        for job_type in ('CARTO_MARKDOWN_GENERATE', 'CARTO_BULK_APPLY'):
            assert any(row['policy'] == 'declared ' + job_type + ' log: completed' and not row['actual_exists']
                       for row in record['rows']), 'clean Markdown/bulk job log must age out: ' + job_type
    if mode in {'override-busy', 'configured-busy'}:
        assert record['races'] and any('u08-protected' in row['protected_ids'] and row['protected_paths'] for row in record['collector_calls'])
    return {'mode': mode, 'removed': sum(not row['actual_exists'] for row in record['rows']),
            'kept': sum(row['actual_exists'] for row in record['rows']), 'gc_duration_s': record['gc_duration_s']}


def collect(lane):
    records = [json.loads(path.read_text(encoding='utf-8')) for path in sorted((lane / 'startup-evidence').glob('*/result.json'))]
    assert len(records) == 3, 'each actual interpreter needs its own startup receipt'
    result = {'records': records, 'summaries': [verify(row) for row in records]}
    write_json(lane / 'independent-startup-oracle.json', result)
    return result


def _breadth_model_record(mode):
    """A compact record whose rows carry each breadth disposition class.

    Model input for the detector only: every fact verify() reads is
    represented, so a mutated copy must fail its exact new assertion.
    """
    def row(policy, *, kept=False):
        before = {'bytes': 24, 'physical_lfs': 1, 'sha256': 'a' * 64}
        return {'path': '/private/lane/' + policy, 'policy': policy, 'expected_exists': kept,
                'before': before, 'expected_after': before,
                'actual_exists': kept, 'actual_after': before if kept else None,
                'before_copy': '/private/lane/home/0000.bin', 'mtime': 0}
    rows = [row('retired diagnostic'), row('young retired diagnostic', kept=True),
            row('aged central generation'),
            row('aged broker-loser/failure per-PID log ages out (7-day rule)'),
            row('central per-PID log just beyond the 7-day boundary ages out'),
            row('central per-PID log just inside the 7-day boundary stays', kept=True),
            row('diagnostic just beyond the 3600 s cutoff ages out'),
            row('diagnostic just inside the 3600 s cutoff stays', kept=True),
            row('durable job result: failed', kept=True),
            row('declared CARTO_MARKDOWN_GENERATE log: completed'),
            row('declared CARTO_BULK_APPLY log: completed'),
            row('declared CARTO_MARKDOWN_GENERATE log: completed_with_warnings', kept=True),
            row('declared CARTO_BULK_APPLY log: completed_with_warnings', kept=True),
            row('POSIX-only redirect path; Windows startup inventory disposition, never swept', kept=True)]
    if mode in DF03_MODES:
        # The opt-out sweeps nothing: every seeded row survives byte-identical.
        for entry in rows:
            entry['expected_exists'] = entry['actual_exists'] = True
            entry['actual_after'] = entry['before']
    rollover_before = {'bytes': 130, 'physical_lfs': 2, 'sha256': 'b' * 64}
    rollovers = [{'path': '/private/lane/logs/glimpse-broker.log', 'before': rollover_before,
                  'before_copy': '/private/lane/home/broker.bin', 'previous_generations': [],
                  'canonical_after': None if mode not in DF03_MODES else rollover_before,
                  'new_generations': ([{**rollover_before, 'path': '/private/lane/logs/glimpse-broker.x.log'}]
                                      if mode not in DF03_MODES else [])}]
    return {'schema': 1, 'pid': 4242, 'mode': mode, 'phase': 'old',
            'owner': 'workflowy_mcp.broker_protocol.gc_logs',
            'stack': [{'function': 'lifespan', 'file': 'server.py', 'line': 1}],
            'gc_duration_s': 0.01,
            'settings': {'file_logging': mode not in DF03_MODES,
                         'absent_central_before': mode in ABSENT_CENTRAL_MODES},
            'rows': rows, 'rollovers': rollovers, 'locks': [], 'races': [],
            'collector_calls': ([] if mode in DF03_MODES
                                else [{'startup_legacy_diagnostics': True, 'protected_ids': [], 'protected_paths': []}]),
            'state_files': [], 'current_capture': {'path': '/private/capture.log',
                'before': {'bytes': 10, 'physical_lfs': 1, 'sha256': 'c' * 64}, 'after': {'bytes': 20, 'physical_lfs': 2, 'sha256': 'd' * 64},
                'before_copy': '/private/lane/home/capture.bin', 'prefix_after_sha256': 'c' * 64},
            'absent_central_after': mode in ABSENT_CENTRAL_MODES,
            'acl_faults': ([{'path': '/private/gc-configured/jobs', 'list_winerror': 5}] if mode == 'absent-denied' else
                           [{'path': p, 'list_winerror': 5} for p in ('/private/gc-configured/refresh', '/private/runtime/uuid_and_glimpse_explorer')]
                           if mode == 'denied-refresh-explorer' else []),
            'fixture_started_qpc': 0.0, 'gc_started_qpc': 0.0, 'gc_completed_qpc': 0.01,
            'fixture_completed_qpc': 0.02}


def test_startup_breadth_detector_accepts_and_rejects_models():
    """Model sensitivity of the three breadth modes' new assertions."""
    import pytest
    from copy import deepcopy
    accepted = {mode: verify(_breadth_model_record(mode)) for mode in BREADTH_MODES}
    assert {value['mode'] for value in accepted.values()} == set(BREADTH_MODES)

    def rejects(mutated, match):
        with pytest.raises(AssertionError, match=match):
            verify(mutated)

    wrong_disposition = deepcopy(_breadth_model_record('absent-denied'))
    wrong_disposition['rows'][4]['expected_exists'] = True  # boundary row claimed kept...
    wrong_disposition['rows'][4]['actual_exists'] = True   # ...consistently, so only the new
    wrong_disposition['rows'][4]['actual_after'] = wrong_disposition['rows'][4]['before']  # pin fails
    rejects(wrong_disposition, 'central aging must still progress')
    aged_producer_kept = deepcopy(_breadth_model_record('absent-denied'))
    aged_producer_kept['rows'][3]['expected_exists'] = True
    aged_producer_kept['rows'][3]['actual_exists'] = True
    aged_producer_kept['rows'][3]['actual_after'] = aged_producer_kept['rows'][3]['before']
    rejects(aged_producer_kept, 'per-PID aging must still remove')
    no_acl = deepcopy(_breadth_model_record('absent-denied'))
    no_acl['acl_faults'] = []
    rejects(no_acl, 'actual ACL fault')
    central_created = deepcopy(_breadth_model_record('absent-denied'))
    central_created['absent_central_after'] = False
    rejects(central_created, 'missing central root was created')
    boundary_kept = deepcopy(_breadth_model_record('denied-refresh-explorer'))
    boundary_kept['rows'][6]['expected_exists'] = True
    boundary_kept['rows'][6]['actual_exists'] = True
    boundary_kept['rows'][6]['actual_after'] = boundary_kept['rows'][6]['before']
    rejects(boundary_kept, 'readable standalone or legacy refresh roots must still age')
    missing_second_fault = deepcopy(_breadth_model_record('denied-refresh-explorer'))
    missing_second_fault['acl_faults'] = missing_second_fault['acl_faults'][:1]
    rejects(missing_second_fault, 'actual ACL faults')
    missing_bulk = deepcopy(_breadth_model_record('denied-refresh-explorer'))
    missing_bulk['rows'] = [row for row in missing_bulk['rows']
                            if not row['policy'].startswith('declared CARTO_BULK_APPLY log:')]
    rejects(missing_bulk, 'missing Markdown/bulk startup log inventory')
    markdown_kept = deepcopy(_breadth_model_record('denied-refresh-explorer'))
    clean_markdown = next(row for row in markdown_kept['rows']
                          if row['policy'] == 'declared CARTO_MARKDOWN_GENERATE log: completed')
    clean_markdown['expected_exists'] = clean_markdown['actual_exists'] = True
    clean_markdown['actual_after'] = clean_markdown['before']
    rejects(markdown_kept, 'clean Markdown/bulk job log must age out')
    swept_df03 = deepcopy(_breadth_model_record('df03-durable'))
    swept_df03['collector_calls'] = [{'startup_legacy_diagnostics': True}]
    rejects(swept_df03, 'flag-zero did not return early')
    lost_durable = deepcopy(_breadth_model_record('df03-durable'))
    for row in lost_durable['rows']:
        if 'durable' in row['policy']:
            row['expected_exists'] = row['actual_exists'] = False
            row['actual_after'] = None
    rejects(lost_durable, 'durable-evidence exception rows')
    rolled_df03 = deepcopy(_breadth_model_record('df03-durable'))
    rolled_df03['rollovers'][0]['new_generations'] = [{'bytes': 130, 'physical_lfs': 2, 'sha256': 'b' * 64, 'path': '/x'}]
    rejects(rolled_df03, 'exception broker bytes changed')
