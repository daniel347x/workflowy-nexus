"""Test-only U08 seeds around the unchanged, installed lifespan GC call.

No collector is invoked here as a substitute for startup. The real lifespan
calls the delegating observer, which seeds only run-private paths, records the
actual call stack, delegates the original owner and compares exact bytes. Native
sharing and directory ACL faults are separate from the injected current-head
and loop-memory protection states. All fixture overhead stays inside L7.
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
}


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
    if suite in {'provider', 'faults'}:
        os.environ.pop('WORKFLOWY_MCP_TEST_RUNTIME_DIR', None)
    if mode == 'missing-central':
        # Capture has already adopted its real launcher file. This *separate*
        # root-absence fixture changes discovery only, never capture handles.
        os.environ['WORKFLOWY_LOG_DIR'] = str(lane / 'absent-central')
    if mode == 'flag-zero':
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

    def seed(self, path, *, keep=False, young=False, policy='retired diagnostic', data=None, existing=False):
        path = Path(path)
        assert path.is_relative_to(self.lane), 'startup fixture escaped its private lane'
        if not existing:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(data if data is not None else ('U08 startup evidence ' + str(path.relative_to(self.lane)) + '\n').encode())
        stamp = self.young if young else self.old
        os.utime(path, (stamp, stamp))
        before = fingerprint(path)
        number = len(self.rows)
        saved = self.home / 'before' / f'{number:04}.bin'
        saved.parent.mkdir(parents=True, exist_ok=True)
        saved.write_bytes(path.read_bytes())
        row = {'path': str(path), 'policy': policy, 'expected_exists': keep or self.mode == 'flag-zero',
               'before': before, 'expected_after': before, 'before_copy': str(saved), 'mtime': stamp}
        self.rows.append(row)
        return row

    def job(self, base, jid, status, *, keep, corrupt=False):
        path = base / ('20260101-000000_' + jid + '.json')
        record = {'id': jid, 'type': 'CARTO_REFRESH', 'status': status,
                  'created_at': '2026-01-01T00:00:00', 'updated_at': '2026-01-01T00:00:00',
                  'logs_path': str(path.with_suffix('.log')), 'cache_refresh_required': False}
        data = b'{ broken fixture head' if corrupt else json.dumps(record).encode()
        row = self.seed(path, keep=keep, policy='current job head: ' + status, data=data)
        self.seed(path.with_suffix('.log'), keep=keep, policy='declared job log: ' + status)
        self.seed(path.with_suffix('') / 'result.json', keep=keep, policy='durable job result: ' + status)
        terminal = status in {'completed', 'cancelled', 'failed', 'completed_with_warnings'}
        self.seed(path.with_suffix('') / 'source.json', keep=keep, policy='durable job source: ' + status)
        self.seed(path.with_suffix('') / 'semantic.weave_journal.json', keep=keep, policy='durable semantic journal: ' + status)
        self.seed(path.with_suffix('') / 'file_refresh' / 'weave.reconcile_debug.log',
                  keep=keep and not terminal, policy='job diagnostic: ' + status)
        return path, record, row

    # @beacon[
    #   id=windows-startup-qualification@seed,
    #   slice_labels=nexus-loading-flow,mci-harness,
    #   kind=ast,
    #   comment=Seeds exact configured historical and jobs-override roots with aged young live terminal durable busy and caller-preserved paths; native sharing and ACL faults plus separately labelled current-head and loop-memory inputs keep independent-root policy observable.,
    # ]
    def prepare(self):
        from workflowy_mcp import broker_protocol as bp, config
        roots = self.roots = bp._diagnostic_path_roots()
        busy = self.mode in {'override-busy', 'configured-busy', 'unreadable-root'}
        durable = self.mode in {'override-durable', 'configured-durable'}
        self.home.mkdir(parents=True, exist_ok=True)
        self.settings = {'jobs_override': os.environ.get('WORKFLOWY_MCP_TEST_RUNTIME_DIR'),
            'configured_jobs': config.get_server_config().paths.cartographer_jobs_dir,
            'configured_refresh': config.get_server_config().paths.cartographer_file_refresh_dir,
            'file_logging': bp.file_logging_enabled(), 'roots': roots,
            'absent_central_before': not Path(roots['logs'][0]).exists()}
        for root in roots['logs']:
            if self.mode == 'missing-central' and root == roots['logs'][0]:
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
#   comment=Checks exact expected removals and unchanged keeps plus unique lossless broker generations real lifespan stack scope protection faults and state bytes; flag-zero is an explicit no-GC exception with the launcher capture still active.,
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
    if mode == 'flag-zero':
        assert not record['settings']['file_logging'] and not record['collector_calls'], 'flag-zero did not return early'
    else:
        assert record['settings']['file_logging']
        assert record['collector_calls'] and all(row['startup_legacy_diagnostics'] for row in record['collector_calls'])
    for row in record['rollovers']:
        if mode == 'flag-zero':
            assert row['canonical_after'] == row['before'] and not row['new_generations'], 'exception broker bytes changed'
        else:
            assert row['canonical_after'] is None and len(row['new_generations']) == 1, 'broker rollover is not a unique rename'
            assert {key: row['new_generations'][0][key] for key in row['before']} == row['before'], 'broker rollover discarded bytes'
    if mode == 'missing-central':
        assert record['settings']['absent_central_before'] and record['absent_central_after'], 'missing central root was created'
    if mode == 'unreadable-root':
        assert len(record['acl_faults']) == 2 and all(row['list_winerror'] == 5 for row in record['acl_faults'])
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
