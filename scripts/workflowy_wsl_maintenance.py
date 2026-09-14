#!/usr/bin/env python3
"""WSL Workflowy uv maintenance; stdlib only, independent of the uv being cleared.

Shutdown and cache discovery are independent. Only positively identified services
are stopped; other cache users (including detached CARTO jobs) block the operation.
No process is identified by searching text embedded in a shell's -c argument.
"""
from __future__ import annotations

import argparse
import dataclasses
import fcntl
import json
import os
from pathlib import Path
import re
import shutil
import signal
import socket
import subprocess
import sys
import time
import uuid

PACKAGE = 'workflowy-nexus-mcp-tools'
QUARANTINE = '.workflowy-nexus-quarantine-'
RESTART = '/mnt/e/__daniel347x/__Dan_Root/__repos/opencode-companion/scripts/restart_oc_server.sh'


class Refusal(RuntimeError):
    pass


def classify(argv: list[str], exe: str) -> str:
    """Exact executable/argument positions, never substrings of arbitrary argv."""
    if not argv:
        return 'other'
    name = Path(exe.removesuffix(' (deleted)')).name
    if name == 'opencode' and len(argv) > 1 and argv[1] == 'serve':
        return 'opencode'
    if name.startswith('python'):
        if len(argv) > 2 and argv[1] == '-m':
            module = argv[2]
            if module == 'workflowy_mcp.broker':
                return 'broker'
            if module == 'workflowy_mcp.server':
                return 'mcp'
            if module.startswith('workflowy_mcp.'):
                return 'worker'
        if len(argv) > 1 and not argv[1].startswith('-'):
            script = Path(argv[1]).name
            if script in ('nexus_map_codebase.py', 'glimpse_deploy_trampoline.py'):
                return 'worker'
            if script == 'workflowy-mcp':
                return 'mcp'
            if script == 'workflowy-glimpse-broker':
                return 'broker'
    if name in ('uv', 'uvx') and 'workflowy-mcp' in argv[1:] and '--from' in argv:
        return 'uvx'
    if name == 'workflowy-mcp':
        return 'mcp'
    if name == 'workflowy-glimpse-broker':
        return 'broker'
    return 'other'


@dataclasses.dataclass
class Proc:
    pid: int
    start: str
    kind: str
    argv: list[str]
    exe: str


def process(pid: int) -> Proc | None:
    p = Path('/proc') / str(pid)
    try:
        if p.stat().st_uid != os.getuid():
            return None
        fields = (p / 'stat').read_text().rsplit(')', 1)[1].split()
        if fields[0] == 'Z':
            return None
        argv = [x.decode(errors='replace') for x in (p / 'cmdline').read_bytes().split(b'\0') if x]
        if not argv:
            return None
        try:
            exe = os.readlink(p / 'exe')
        except PermissionError:
            # WSL's non-dumpable per-user systemd/PAM supervisors are OS
            # services, not Python/uv workers. No generic permission-error skip.
            if argv in (['/usr/lib/systemd/systemd', '--user'], ['(sd-pam)']):
                return None
            raise
        return Proc(pid, fields[19], classify(argv, exe), argv, exe)
    except (FileNotFoundError, ProcessLookupError):
        return None
    except PermissionError as e:
        raise Refusal(f'Cannot inspect same-user PID {pid}: {e}') from e


def snapshot() -> list[Proc]:
    rows = []
    for p in Path('/proc').iterdir():
        if p.name.isdigit() and int(p.name) != os.getpid():
            row = process(int(p.name))
            if row:
                rows.append(row)
    return rows


def under(value: str, root: Path) -> bool:
    value = value.removesuffix(' (deleted)')
    return value == str(root) or value.startswith(str(root) + '/')


def cache_user(p: Proc, roots: list[Path]) -> bool:
    if not roots:
        return False
    values = [p.exe, *p.argv]
    proc = Path('/proc') / str(p.pid)
    try:
        values.append(os.readlink(proc / 'cwd'))
        values.extend((proc / 'maps').read_text().splitlines())
        # VIRTUAL_ENV catches some python -m workers whose interpreter symlink
        # resolves outside the cached environment.
        env = (proc / 'environ').read_bytes().split(b'\0')
        values.extend(x.split(b'=', 1)[1].decode(errors='replace') for x in env
                      if x.startswith(b'VIRTUAL_ENV='))
        for fd in (proc / 'fd').iterdir():
            try:
                values.append(os.readlink(fd))
            except FileNotFoundError:
                pass
    except (FileNotFoundError, ProcessLookupError):
        return False
    except PermissionError as e:
        raise Refusal(f'Cannot inspect cache references of PID {p.pid}: {e}') from e
    return any(under(v, r) or (' ' + str(r) + '/') in v for r in roots for v in values)


def archive_kind(path: Path) -> str | None:
    if path.is_symlink() or not path.is_dir() or path.name.startswith(QUARANTINE):
        return None
    if any(path.glob('lib/python*/site-packages/workflowy_mcp')) or (path / 'workflowy_mcp').is_dir():
        return 'package'
    if any(path.glob('lib/python*/site-packages/workflowy_nexus_mcp_tools-*.dist-info')):
        return 'metadata'
    if any(os.path.lexists(path / 'bin' / x) for x in ('workflowy-mcp', 'workflowy-glimpse-broker')):
        return 'launcher-only'
    return None


def children(path: Path):
    return list(path.iterdir()) if path.is_dir() else []


def discover(root: Path, keep_git: bool = False):
    archives = [p for p in children(root / 'archive-v0') if archive_kind(p)]
    links = []
    for group in children(root / 'environments-v2'):
        if group.is_symlink():
            continue
        for p in children(group):
            if p.is_symlink():
                if any(p.resolve(strict=False) == a for a in archives):
                    links.append(p)
            elif archive_kind(p):
                # Some uv versions store real environments here.
                archives.append(p)
    checkouts = []
    if not keep_git:
        for p in children(root / 'git-v0' / 'checkouts'):
            if p.is_symlink() or p.name.startswith(QUARANTINE):
                continue
            if any(re.search(r'^name\s*=\s*[\"\x27]workflowy-nexus-mcp-tools[\"\x27]',
                             f.read_text(), re.M) for f in p.glob('*/pyproject.toml')):
                checkouts.append(p)
    return archives, links, checkouts


def broker_target():
    env = {}
    cfg = Path.home() / '.config/opencode/opencode.json'
    if cfg.exists():
        data = json.loads(cfg.read_text())
        mcp = data.get('mcp', {})
        env = mcp.get('servers', mcp).get('workflowy', {}).get('environment', {})
    host = os.environ.get('WORKFLOWY_BROKER_DIAL_HOST') or env.get('WORKFLOWY_BROKER_DIAL_HOST')
    if not host:
        route = subprocess.run(['ip', 'route', 'show', 'default'], capture_output=True, text=True, check=True).stdout.split()
        host = route[route.index('via') + 1] if 'via' in route else '127.0.0.1'
    port = int(os.environ.get('WORKFLOWY_BROKER_PORT') or env.get('WORKFLOWY_BROKER_PORT', 8765))
    return host, port


def reachable(host, port):
    try:
        with socket.create_connection((host, port), timeout=1):
            return True
    except OSError:
        return False


def listeners(port):
    r = subprocess.run(['ss', '-H', '-ltnp', f'sport = :{port}'], capture_output=True, text=True, timeout=5, check=True)
    return r.stdout.strip()


def report(label, rows, host, port):
    print(f'\n=== {label} ===')
    for kind in ('opencode', 'mcp', 'uvx', 'broker'):
        found = [p for p in rows if p.kind == kind]
        print(f'  WSL {kind:9}: {len(found)}' + ('  PIDs ' + ', '.join(str(p.pid) for p in found) if found else ''))
    local = bool(listeners(port))
    remote = reachable(host, port)
    print(f'  WSL listener :{port}: {"YES" if local else "none"}')
    print(f'  Configured broker {host}:{port}: {"reachable (TCP)" if remote else "NOT reachable"}')
    print('  TCP reachability is not broker identity or proof of tab registration.')
    return local, remote


def stop(p: Proc):
    current = process(p.pid)
    if current is None or current.start != p.start:
        print(f'  {p.kind} PID {p.pid}: already exited')
        return
    if current.kind != p.kind or p.kind not in ('opencode', 'mcp', 'uvx', 'broker'):
        raise Refusal(f'PID {p.pid} identity changed; refusing to signal')
    print(f'  Stopping {p.kind} PID {p.pid}', flush=True)
    os.kill(p.pid, signal.SIGTERM)
    deadline = time.monotonic() + 12
    while time.monotonic() < deadline:
        current = process(p.pid)
        if current is None or current.start != p.start:
            print(f'    PID {p.pid}: verified exited')
            return
        time.sleep(.15)
    # Refuse rather than escalate to SIGKILL: an unresponsive service may still
    # own work. Cache deletion is never worth destroying an active writer.
    raise Refusal(f'PID {p.pid} did not stop after SIGTERM; cache untouched')


def quarantine_delete(p: Path):
    target = p.with_name(QUARANTINE + p.name + '-' + uuid.uuid4().hex)
    p.rename(target)
    try:
        shutil.rmtree(target)
    except OSError as e:
        raise Refusal(f'Quarantined but not deleted: {target}: {e}') from e


def restart_hint():
    restart = os.environ.get('OPENCODE_RESTART_SCRIPT', RESTART)
    print('\nNext: start the Windows MCP/broker first (WSL is configured to use it).')
    print('Then paste into PowerShell; no outer &, setsid, sleep or pipe is needed:')
    print(f'wsl bash -lc "bash {restart}"')


# @beacon[
#   id=wsl-cache@maintenance,
#   slice_labels=nexus--maintenance,
#   kind=ast,
#   comment=WSL stop/preflight/scoped-cache-clear; shutdown is independent of cache contents,
# ]
def run(args):
    root = args.cache_root
    if root is None:
        root = Path(subprocess.check_output(['uv', 'cache', 'dir'], text=True, timeout=10).strip())
    root = root.expanduser().absolute()
    # WSL cleanup must not cross into a mounted Windows cache.
    if root == Path('/') or root == Path.home() or str(root).startswith('/mnt/'):
        raise Refusal(f'Not a WSL-local cache root: {root}')
    host, port = broker_target()
    archives, links, git = discover(root, args.keep_git_checkouts)
    before_rows = snapshot()
    rows = before_rows
    before = report('BEFORE', rows, host, port)
    print(f'\nCache: {root}\nSelected: {len(archives)} archives/environments, {len(links)} links, {len(git)} git checkout groups')
    if not archives and not links and not git:
        print('Cache already clean; requested shutdown steps STILL run.')
    for p in archives + git:
        print('  ' + str(p))

    selected = ({'opencode'} if args.stop_opencode else set()) | ({'mcp', 'uvx', 'broker'} if args.kill_mcp else set())
    roots = archives + git + links
    # Read-only blocker preflight BEFORE stopping any service. Never kill a
    # detached worker, including one whose cached files were previously removed.
    blockers = [p for p in rows if p.kind == 'worker' or
                (p.kind not in selected and cache_user(p, roots))]
    for p in blockers:
        print(f'  BLOCKER PID {p.pid} ({p.kind}); not killed')
    if args.dry_run:
        print('DRY RUN: no signals, no deletions.')
        print('Would stop: ' + ', '.join(f'{p.kind} PID {p.pid}' for p in rows if p.kind in selected))
        restart_hint()
        return 0
    if blockers:
        raise Refusal('Cache in use; let background work finish. No processes stopped and no cache entries touched.')
    if args.kill_windows_broker:
        raise Refusal('Windows broker shutdown is manual: stop Windows MCP hosts, then close its broker window. No automatic cross-OS process kill.')
    if not args.yes and input('Stop selected services and clear selected cache entries? [y/N] ').lower() != 'y':
        print('Cancelled; nothing changed.')
        return 0

    # Stop producers before the broker, irrespective of whether the cache exists.
    for kind in ('opencode', 'uvx', 'mcp', 'broker'):
        if kind not in selected:
            continue
        for p in snapshot():
            if p.kind == kind:
                stop(p)
    rows = snapshot()
    survivors = [p for p in rows if p.kind in selected]
    # An unknown listener is a blocker, NEVER authority to kill an arbitrary PID.
    if args.kill_mcp and listeners(port):
        raise Refusal(f'WSL port {port} is still listening; cache untouched. No unidentified process was killed.')
    if survivors or any(p.kind == 'worker' or cache_user(p, roots) for p in rows):
        raise Refusal('Service survived/respawned or cache remains in use; cache untouched')
    for p in links:
        p.unlink()
    for p in archives + git:
        quarantine_delete(p)
    remaining = discover(root, args.keep_git_checkouts)
    if any(remaining):
        raise Refusal('Workflowy cache entries remain/reappeared; do not start another cleanup automatically')
    after_rows = snapshot()
    after = report('AFTER — verified', after_rows, host, port)
    if any(p.kind in selected for p in after_rows):
        raise Refusal('A service respawned during maintenance; inspect before restarting')
    print(f'\nRemoved: {len(archives)} archives/environments, {len(links)} links, {len(git)} checkout groups')
    for kind in ('opencode', 'mcp', 'uvx', 'broker'):
        print(f'  WSL {kind}: {sum(p.kind == kind for p in before_rows)} -> {sum(p.kind == kind for p in after_rows)}')
    print(f'  WSL listener: {before[0]} -> {after[0]}; configured broker reachable: {before[1]} -> {after[1]}')
    print('Windows processes/cache were not modified. Shutdown flags apply only to WSL services.')
    print('SUCCESS: requested shutdown verified; selected cache entries cleared.')
    restart_hint()
    return 0


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--dry-run', action='store_true')
    parser.add_argument('--yes', '-y', action='store_true')
    parser.add_argument('--stop-opencode', action='store_true')
    parser.add_argument('--kill-mcp', action='store_true')
    parser.add_argument('--kill-windows-broker', action='store_true', help='Deprecated; manual Windows broker stop required')
    parser.add_argument('--keep-git-checkouts', action='store_true')
    parser.add_argument('--cache-root', type=Path)
    args = parser.parse_args()
    if sys.platform != 'linux':
        parser.error('Run this script inside WSL/Linux')
    # Serializes this maintenance tool; user must keep hosts stopped while it runs.
    lock = Path(f'/tmp/workflowy-uv-maintenance-{os.getuid()}.lock').open('a')
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        return run(args)
    except (Refusal, OSError, ValueError, subprocess.SubprocessError) as e:
        print(f'REFUSED / FAILED: {e}', file=sys.stderr)
        return 3
    finally:
        lock.close()


if __name__ == '__main__':
    sys.exit(main())
