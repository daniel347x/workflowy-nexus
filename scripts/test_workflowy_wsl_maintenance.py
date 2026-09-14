#!/usr/bin/env python3
"""Regression tests; no production process is signalled and no live cache is used."""
import argparse
import contextlib
import io
from pathlib import Path
import tempfile
import subprocess
import sys
import time
import unittest
from unittest.mock import patch
import workflowy_wsl_maintenance as m


class MaintenanceTests(unittest.TestCase):
    def test_classifier_does_not_match_shell_command_text(self):
        self.assertEqual(m.classify(['bash', '-lc', 'opencode serve; workflowy-mcp'], '/usr/bin/bash'), 'other')
        self.assertEqual(m.classify(['python3', '-c', 'print("workflowy-mcp")'], '/usr/bin/python3'), 'other')

    def test_classifier_services_are_distinct(self):
        self.assertEqual(m.classify(['opencode', 'serve', '--port', '4096'], '/home/u/.opencode/bin/opencode'), 'opencode')
        self.assertEqual(m.classify(['opencode', 'attach', 'x'], '/home/u/.opencode/bin/opencode'), 'other')
        self.assertEqual(m.classify(['python', '-m', 'workflowy_mcp.broker'], '/usr/bin/python3.12'), 'broker')
        self.assertEqual(m.classify(['python', '/cache/bin/workflowy-mcp'], '/usr/bin/python3.12'), 'mcp')
        self.assertEqual(m.classify(['uv', 'tool', 'uvx', '--from', 'url', 'workflowy-mcp'], '/bin/uv'), 'uvx')

    def test_workers_never_classified_as_killable_service(self):
        self.assertEqual(m.classify(['python', '-m', 'workflowy_mcp.jobs.worker'], '/bin/python3'), 'worker')
        self.assertEqual(m.classify(['python', '/cache/nexus_map_codebase.py', '--job'], '/bin/python3'), 'worker')

    def test_path_boundary(self):
        self.assertTrue(m.under('/cache/ABC/bin/python', Path('/cache/ABC')))
        self.assertFalse(m.under('/cache/ABCD/bin/python', Path('/cache/ABC')))

    def fixtures(self, root):
        ours = root / 'archive-v0/OURS'
        (ours / 'bin').mkdir(parents=True)
        (ours / 'bin/workflowy-mcp').touch()
        other = root / 'archive-v0/OTHER'
        other.mkdir()
        (other / 'keep').touch()
        group = root / 'environments-v2/GROUP'
        group.mkdir(parents=True)
        (group / 'OURS').symlink_to('../../archive-v0/OURS')
        (group / 'FOREIGN').symlink_to('../../archive-v0/MISSING')
        checkout = root / 'git-v0/checkouts/OURS/COMMIT'
        checkout.mkdir(parents=True)
        (checkout / 'pyproject.toml').write_text('[project]\nname = "workflowy-nexus-mcp-tools"\n')
        return ours, other, group, checkout

    def test_discovery_package_scope(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            ours, other, group, checkout = self.fixtures(root)
            self.assertEqual(m.discover(root), ([ours], [group/'OURS'], [checkout.parent]))
            self.assertEqual(m.discover(root, True)[2], [])

    def exercise(self, root, rows, *, dry=False, listeners='', cache_busy=False):
        args = argparse.Namespace(cache_root=root, keep_git_checkouts=False, stop_opencode=True,
                                  kill_mcp=True, dry_run=dry, yes=True, kill_windows_broker=False)
        live = list(rows)
        stopped = []
        def stop(p):
            stopped.append(p.kind)
            live.remove(p)
        output = io.StringIO()
        with patch.object(m, 'snapshot', side_effect=lambda: list(live)), patch.object(m, 'stop', side_effect=stop), \
             patch.object(m, 'broker_target', return_value=('127.0.0.1',8765)), \
             patch.object(m, 'reachable', return_value=False), patch.object(m, 'listeners', return_value=listeners), \
             patch.object(m, 'cache_user', return_value=cache_busy), contextlib.redirect_stdout(output):
            result = m.run(args)
        return result, stopped, output.getvalue()

    def test_empty_cache_still_stops_services_and_prints_restart(self):
        with tempfile.TemporaryDirectory() as temp:
            rows = [m.Proc(123,'start',kind,[], '') for kind in ('opencode','uvx','mcp','broker')]
            result, stopped, output = self.exercise(Path(temp), rows)
            self.assertEqual(stopped, ['opencode','uvx','mcp','broker'])
            self.assertEqual(result, 0)
            self.assertIn('restart_oc_server.sh', output)
            self.assertIn('WSL opencode: 1 -> 0', output)

    def test_missing_cache_still_stops_services(self):
        with tempfile.TemporaryDirectory() as temp:
            result, stopped, _ = self.exercise(Path(temp)/'missing', [m.Proc(123,'start','opencode',[], '')])
            self.assertEqual(stopped, ['opencode'])
            self.assertEqual(result, 0)

    def test_dry_run_never_stops_or_deletes(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            ours, _, _, _ = self.fixtures(root)
            _, stopped, output = self.exercise(root, [m.Proc(123,'s','mcp',[], '')], dry=True)
            self.assertEqual(stopped, [])
            self.assertTrue(ours.exists())
            self.assertIn('no signals, no deletions', output)

    def test_scoped_deletion_and_foreign_dangling_link_survive(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            ours, other, group, checkout = self.fixtures(root)
            self.exercise(root, [])
            self.assertFalse(ours.exists())
            self.assertTrue((other/'keep').exists())
            self.assertTrue((group/'FOREIGN').is_symlink())
            self.assertFalse((group/'OURS').is_symlink())
            self.assertFalse(checkout.exists())

    def test_worker_refusal_precedes_any_stop(self):
        with tempfile.TemporaryDirectory() as temp:
            with patch.object(m, 'stop') as stop:
                with self.assertRaises(m.Refusal):
                    self.exercise(Path(temp), [m.Proc(123,'s','worker',[], '')])
                stop.assert_not_called()

    def test_unknown_port_owner_not_killed(self):
        with tempfile.TemporaryDirectory() as temp:
            with self.assertRaises(m.Refusal):
                self.exercise(Path(temp), [], listeners='unknown listener')

    def test_real_owned_dummy_broker_stops(self):
        with tempfile.TemporaryDirectory() as temp:
            package = Path(temp)/'workflowy_mcp'
            package.mkdir()
            (package/'__init__.py').touch()
            (package/'broker.py').write_text('import time; time.sleep(60)\n')
            child = subprocess.Popen([sys.executable, '-m', 'workflowy_mcp.broker'], cwd=temp)
            try:
                time.sleep(.1)
                row = m.process(child.pid)
                self.assertEqual(row.kind, 'broker')
                m.stop(row)
                child.wait(timeout=3)
                self.assertIsNone(m.process(child.pid))
            finally:
                if child.poll() is None:
                    child.terminate()
                    child.wait(timeout=3)

    def test_pid_reuse_is_not_signalled(self):
        original = m.Proc(123,'old','mcp',[], '')
        with patch.object(m, 'process', return_value=m.Proc(123,'new','mcp',[],'')), patch.object(m.os, 'kill') as kill:
            m.stop(original)
            kill.assert_not_called()


if __name__ == '__main__':
    unittest.main()
