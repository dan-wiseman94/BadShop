"""Contract checks for reporting failures and cleaning up verification processes."""
import hashlib
import importlib.util
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import psutil

SCRIPT = Path(__file__).resolve().parents[1] / 'verify.py'
spec = importlib.util.spec_from_file_location('verify', SCRIPT)
verify = importlib.util.module_from_spec(spec)
spec.loader.exec_module(verify)


class ProofTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.output = self.root / 'artifacts/verification/selected'
        self.output.mkdir(parents=True)
        self.marker = self.output / 'summary.running.json'
        self.receipt = self.output / 'summary.receipt.json'
        self.enterContext(patch.object(verify, 'ROOT', self.root))
        self.enterContext(patch.object(sys, 'argv', ['verify.py', 'python', '--output', str(self.output),
                                                    '--python-test', 'demo.py::first', '--python-test', 'extra.py']))
        subprocess.run(['git', 'init', '-q', '-b', 'main', str(self.root)], check=True)
        (self.root / '.gitignore').write_text('artifacts/\n')
        subprocess.run(['git', 'add', '.gitignore'], cwd=self.root, check=True)
        subprocess.run(['git', '-c', 'user.name=Fixture', '-c', 'user.email=fixture@example.invalid',
                        'commit', '-qm', 'base'], cwd=self.root, check=True)
        (self.root / 'demo.py').write_text('test')

    def command(self, checks, name, command, **options):
        log = checks.output / (name + '.log')
        log.write_bytes(b'command and output')
        (checks.output / 'tests.xml').write_bytes(b'<testsuite tests="3" skipped="1"/>')
        return checks.record(name, 'passed', exit_code=0, log=str(log))

    def invoke(self, command):
        with patch.object(verify.Checks, 'run', command):
            return verify.main()

    def test_running_identity_becomes_exact_terminal_receipt(self):
        self.receipt.write_text('stale')
        source = verify.snapshot(self.root)
        active = {}

        def stage(checks, *args, **kwargs):
            self.assertTrue(self.marker.is_file())
            self.assertFalse(self.receipt.exists())
            active.update(json.loads(self.marker.read_bytes()))
            (self.root / 'demo.py').write_text('changed')
            return self.command(checks, *args, **kwargs)

        self.assertEqual(self.invoke(stage), 0)
        self.assertFalse(self.marker.exists())
        seal = json.loads(self.receipt.read_bytes())
        self.assertEqual(active.pop('schema'), 'mc-running-v1')
        self.assertEqual(active, {key: seal[key] for key in ('producer', 'runId', 'root', 'platform',
                                                             'startedAt', 'revision', 'scope', 'selectors')})
        self.assertRegex(seal['runId'], r'^[a-f0-9]{32}$')
        self.assertGreaterEqual(seal['finishedAt'], active['startedAt'])
        self.assertEqual(seal['root'], str(self.root))
        self.assertEqual(seal['revision'], source['revision'])
        self.assertEqual(seal['scope'], 'python')
        self.assertEqual(seal['selectors'], ['python:demo.py::first', 'python:extra.py'])
        self.assertEqual(seal['startFingerprint'], source['fingerprint'])
        self.assertEqual(seal['endFingerprint'], verify.snapshot(self.root)['fingerprint'])
        self.assertNotEqual(seal['startFingerprint'], seal['endFingerprint'])
        self.assertEqual(seal['inputs'], source['changes'])
        self.assertEqual((seal['schema'], seal['producer'], seal['exitCode'], seal['executed'], seal['skipped']),
                         ('mc-proof-v1', 'badshop', 0, 2, 1))
        self.assertEqual(seal['files'], {p: hashlib.sha256((self.output/p).read_bytes()).hexdigest()
                                         for p in ('tests.xml', 'python-focused.log')})
        self.assertEqual(seal['reportSha256'], hashlib.sha256((self.output/'summary.json').read_bytes()).hexdigest())
        self.assertNotIn('command and output', self.receipt.read_text())

    def test_missing_focused_report_keeps_terminal_failure(self):
        def failed(checks, name, *args, **kwargs):
            log = checks.output / (name + '.log')
            log.write_text('failed to launch')
            return checks.record(name, 'failed', exit_code=None, log=str(log))

        self.assertEqual(self.invoke(failed), 1)
        self.assertFalse(self.marker.exists())
        seal = json.loads(self.receipt.read_bytes())
        self.assertEqual(seal['exitCode'], 1)
        self.assertIsNone(seal['executed'])
        self.assertEqual(list(seal['files']), ['python-focused.log'])

    def test_missing_log_cannot_seal_success_or_change_exit(self):
        def lost(checks, *args, **kwargs):
            passed = self.command(checks, *args, **kwargs)
            (self.output / 'python-focused.log').unlink()
            return passed

        self.assertEqual(self.invoke(lost), 0)
        self.assertFalse(self.receipt.exists())

    def test_foreign_or_linked_check_log_cannot_seal_success(self):
        outside = self.root / 'other.log'
        outside.write_text('private')

        def foreign(checks, *args, **kwargs):
            self.command(checks, *args, **kwargs)
            checks.results[-1]['log'] = str(outside)
            return True

        self.assertEqual(self.invoke(foreign), 0)
        self.assertFalse(self.receipt.exists())

        def linked(checks, *args, **kwargs):
            self.command(checks, *args, **kwargs)
            log = self.output / 'python-focused.log'
            log.unlink()
            log.hardlink_to(outside)
            return True

        self.assertEqual(self.invoke(linked), 0)
        self.assertFalse(self.receipt.exists())

    def test_harness_does_not_write_through_linked_summary(self):
        outside = self.root / 'other.txt'
        outside.write_text('preserve')
        (self.output / 'summary.json').hardlink_to(outside)
        self.assertEqual(self.invoke(lambda *a, **kw: self.command(*a, **kw)), 0)
        self.assertEqual(outside.read_text(), 'preserve')

    def test_interruption_cannot_reuse_old_focused_evidence(self):
        sys.argv[1:] = ['browser', '--output', str(self.output), '--browser-test', 'e2e/x.ts', '--test-name', 'one']
        (self.output / 'tests.json').write_text('{}')

        def interrupt(checks, *args, **kwargs):
            raise KeyboardInterrupt

        with patch.object(verify, 'package_manager', return_value=['pnpm']):
            self.assertEqual(self.invoke(interrupt), 130)
        seal = json.loads(self.receipt.read_bytes())
        self.assertEqual(seal['exitCode'], 130)
        self.assertEqual(seal['selectors'], ['browser:e2e/x.ts', 'name:one'])
        self.assertEqual(seal['files'], {})
        self.assertFalse(self.marker.exists())

    def test_hard_stop_leaves_only_new_running_identity(self):
        self.receipt.write_text('stale')

        def crash(*args, **kwargs):
            raise SystemExit(9)

        with self.assertRaises(SystemExit):
            self.invoke(crash)
        self.assertTrue(self.marker.exists())
        self.assertFalse(self.receipt.exists())

    def test_pair_must_be_explicit_valid_and_wsl_only(self):
        base = sys.argv.copy()
        target = str(self.root / 'target')
        with patch.object(verify.proof, 'system', return_value='linux'):
            for extra in (['--mc-pair', 'label'], ['--mc-export', target],
                          ['--mc-export', target, '--mc-pair', 'bad.id'],
                          ['--mc-export', target, '--mc-pair', 'x' * 65],
                          ['--mc-export', target, '--mc-pair', 'label']):
                with self.subTest(args=extra), patch.object(sys, 'argv', base + extra), self.assertRaises(SystemExit) as err:
                    verify.main()
                self.assertEqual(err.exception.code, 2)
        self.assertFalse(self.marker.exists())

    def paired(self):
        # Real prepare/receive manifests and two disposable Git checkouts; no live WSL workspace.
        import wsl_task
        private = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        target = private / 'windows'
        subprocess.run(['git', 'clone', '-q', str(self.root), str(target)], check=True)
        (target / 'scripts').mkdir()
        (target / 'scripts/verify.py').write_text('fixture')
        (target / 'demo.py').write_text('test')
        archive = wsl_task.export(target, private / 'transfer', ['scripts', 'demo.py'])
        prefix = private / 'linux'
        subprocess.run(['git', 'clone', '-q', '--bare', str(target), str(prefix / 'repo.git')], check=True)
        self.root = prefix / 'worktrees/fixture'
        wsl_task.receive(archive, self.root, prefix, deps=False)
        self.enterContext(patch.object(verify, 'ROOT', self.root))
        self.output = self.root / 'artifacts/verification/selected'
        self.output.mkdir()
        self.receipt = self.output / 'summary.receipt.json'
        sys.argv[3] = str(self.output)
        sys.argv.extend(['--mc-export', str(target), '--mc-pair', 'Folder_2-a'])
        if os.environ.get('BADSHOP_TEST_WSL_EXPORT') == '1':
            self.assertEqual(verify.proof.system(), 'linux-wsl')
            return target  # Native interop, still confined to this disposable worktree.
        # Replace only WSL platform detection, interop and path translation.
        self.enterContext(patch.object(verify.proof, 'system', return_value='linux-wsl'))
        self.enterContext(patch.object(verify.proof, 'windows_path', side_effect=str))
        self.enterContext(patch.object(verify.proof, 'windows_python', return_value=[sys.executable]))
        return target

    def test_explicit_export_publishes_only_sealed_files(self):
        target = self.paired()
        (self.output / '.env').write_text('excluded')
        self.assertEqual(self.invoke(lambda *a, **kw: self.command(*a, **kw)), 0)
        seal = json.loads(self.receipt.read_bytes())
        self.assertEqual((seal['platform'], seal['pairing'], seal['omitted']), ('linux-wsl', 'Folder_2-a', []))
        final = target / 'artifacts/verification' / ('mc-wsl-' + seal['runId'])
        self.assertEqual({p.name for p in final.iterdir()}, {'tests.xml', 'python-focused.log', 'summary.json',
                                                              'summary.receipt.json'})
        for file in final.iterdir():
            self.assertEqual(file.read_bytes(), (self.output / file.name).read_bytes())

    def test_unproved_transfer_never_publishes(self):
        target = self.paired()
        sync = self.output.parent / 'wsl-sync.json'
        ready = self.output.parent / 'wsl-ready.json'
        original = {f: f.read_bytes() for f in (sync, ready)}
        for file, update in ((sync, None), (ready, None), (sync, {'revision': '0' * 40}),
                             (ready, {'worktree': 'other'}), (sync, {'source': {}}),
                             (ready, {'files': {}}), (sync, {'omitted_untracked': ['not-synced.py']})):
            with self.subTest(file=file, update=update):
                if update is None:
                    file.unlink()
                else:
                    file.write_text(json.dumps(json.loads(original[file]) | update))
                try:
                    self.assertEqual(self.invoke(lambda *a, **kw: self.command(*a, **kw)), 0)
                    self.assertFalse(list(target.glob('artifacts/verification/mc-wsl-*')))
                    if update and 'omitted_untracked' in update:
                        self.assertEqual(json.loads(self.receipt.read_bytes())['omitted'], ['not-synced.py'])
                finally:
                    file.write_bytes(original[file])

    def test_transfer_refuses_linux_drift_even_if_windows_matches(self):
        target = self.paired()
        for tree in (self.root, target):
            (tree / 'demo.py').write_text('mutated')
            (tree / 'extra.py').write_text('extra')
        self.assertEqual(self.invoke(lambda *a, **kw: self.command(*a, **kw)), 0)
        self.assertFalse(list(target.glob('artifacts/verification/mc-wsl-*')))

    def test_transfer_refuses_windows_drift(self):
        target = self.paired()
        (target / 'demo.py').write_text('mutated')
        self.assertEqual(self.invoke(lambda *a, **kw: self.command(*a, **kw)), 0)
        self.assertFalse(list(target.glob('artifacts/verification/mc-wsl-*')))

    def test_native_receiver_refuses_collision_and_hash_failure(self):
        target = self.paired()
        self.assertEqual(self.invoke(lambda *a, **kw: self.command(*a, **kw)), 0)
        seal = json.loads(self.receipt.read_bytes())
        checksum = verify.proof.digest(self.receipt)
        final = target / 'artifacts/verification' / ('mc-wsl-' + seal['runId'])
        with self.assertRaises(subprocess.CalledProcessError):
            verify.proof.export(target, self.output, seal, checksum)
        self.assertEqual(verify.proof.digest(final / self.receipt.name), checksum)
        shutil.rmtree(final)
        (self.output / 'python-focused.log').write_text('tampered')
        with self.assertRaises(subprocess.CalledProcessError):
            verify.proof.export(target, self.output, seal, checksum)
        self.assertFalse(final.exists())
        self.assertFalse(list(target.glob('artifacts/.mc-wsl-*')))

    def test_native_receipt_requires_app_evidence(self):
        sys.argv[1:] = ['desktop', '--output', str(self.output)]

        def capture(args, checks):
            for name in ('native', 'launcher'):
                log = checks.output / f'{name}-desktop.log'
                log.write_bytes(b'cli')
                for suffix in ('.log', '.png', '.ready.json', '.metrics.json'):
                    (checks.output / (name + suffix)).write_bytes(b'smoke')
                checks.record(name + '-desktop', 'passed', exit_code=0, log=str(log))
            return 0

        with patch.object(verify, 'run_checks', capture):
            self.assertEqual(verify.main(), 0)
        seal = json.loads(self.receipt.read_bytes())
        self.assertEqual(seal['selectors'], [])
        self.assertIsNone(seal['executed'])
        self.assertEqual(set(seal['files']), {prefix + suffix for prefix in ('native', 'launcher')
                                              for suffix in ('-desktop.log', '.log', '.ready.json', '.metrics.json', '.png')})

    def test_export_rejects_sensitive_log(self):
        target = self.paired()

        def sensitive(checks, *args, **kwargs):
            self.command(checks, *args, **kwargs)
            (self.output / 'python-focused.log').write_bytes(b'Authorization: Bearer ***')
            return True

        self.assertEqual(self.invoke(sensitive), 0)
        self.assertFalse(list(target.glob('artifacts/verification/mc-wsl-*')))
        self.assertTrue(self.receipt.is_file())

    def test_export_refuses_linked_evidence_folder(self):
        target = self.paired()
        outside = target.parent / 'other'
        outside.mkdir()
        link = target / 'artifacts'
        if sys.platform == 'win32':
            subprocess.run(['cmd.exe', '/c', 'mklink', '/J', str(link), str(outside)], check=True)
        else:
            link.symlink_to(outside, target_is_directory=True)
        self.assertEqual(self.invoke(lambda *a, **kw: self.command(*a, **kw)), 0)
        self.assertFalse(list(outside.iterdir()))

    def test_untrusted_summary_replacement_cannot_be_sealed(self):
        def replace(args, checks):
            self.command(checks, 'python-focused', [])
            checks.record('test-selection', 'passed', executed=2, skipped=1)
            (self.output / 'summary.json').write_bytes(b'{}')
            return 0

        with patch.object(verify, 'run_checks', replace):
            self.assertEqual(verify.main(), 0)
        self.assertFalse(self.receipt.exists())


class VerificationTests(unittest.TestCase):
    def test_runs_the_resolved_package_manager_including_its_windows_suffix(self):
        with patch.object(verify.shutil, 'which', return_value=r'C:\Program Files\nodejs\pnpm.cmd'):
            self.assertEqual(verify.package_manager(), [r'C:\Program Files\nodejs\pnpm.cmd'])

    def test_concurrent_runs_cannot_share_a_checkout(self):
        with tempfile.TemporaryDirectory() as directory:
            lock = Path(directory) / 'verify.lock'
            code = ('from pathlib import Path; from scripts.verify import checkout_lock; '
                    f'checkout_lock(Path({str(lock)!r})).__enter__()')
            with verify.checkout_lock(lock):
                result = subprocess.run([sys.executable, '-c', code], cwd=verify.ROOT,
                                        capture_output=True, text=True, check=False, timeout=10)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn('Another verification run', result.stderr)
            with verify.checkout_lock(lock):
                pass  # The OS releases the lock when the owning run exits.

    def test_failure_is_retained_and_never_reported_as_pass(self):
        with tempfile.TemporaryDirectory() as directory:
            checks = verify.Checks(Path(directory))
            self.assertFalse(checks.run('broken', [sys.executable, '-c',
                'print("useful failure detail"); raise SystemExit(7)']))
            summary = json.loads((Path(directory) / 'summary.json').read_text())
            self.assertEqual(summary['checks'][0]['status'], 'failed')
            self.assertEqual(summary['checks'][0]['exit_code'], 7)
            self.assertIn('useful failure detail', (Path(directory) / 'broken.log').read_text())

    def test_missing_executable_is_a_failure_with_evidence(self):
        with tempfile.TemporaryDirectory() as directory:
            checks = verify.Checks(Path(directory))
            self.assertFalse(checks.run('missing', [str(Path(directory) / 'absent')]))
            self.assertIsNone(checks.results[0]['exit_code'])
            self.assertTrue(checks.results[0]['error'])

    def test_timeout_kills_owned_descendants(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            pidfile = root / 'child.pid'
            code = ('import subprocess, sys, time; from pathlib import Path; '
                    'p = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"]); '
                    f'Path({str(pidfile)!r}).write_text(str(p.pid)); time.sleep(60)')
            checks = verify.Checks(root)
            self.assertFalse(checks.run('timeout', [sys.executable, '-c', code], timeout=2))
            self.assertIn('Timed out', checks.results[0]['error'])
            pid = int(pidfile.read_text())
            try:
                self.assertEqual(psutil.Process(pid).status(), psutil.STATUS_ZOMBIE)
            except psutil.NoSuchProcess:
                pass

    def test_help_does_not_start_checks(self):
        result = subprocess.run([sys.executable, str(SCRIPT), '--help'], capture_output=True, text=True, check=False)
        self.assertEqual(result.returncode, 0)
        self.assertIn('doctor', result.stdout)

    def test_rejects_options_that_would_narrow_or_skip_full_checks(self):
        for args in (['all', '--browser-test', 'controller'],
                     ['browser', '--browser-test=--pass-with-no-tests'],
                     ['quick', '--browser-workers', '2'],
                     ['desktop', '--core-workers', '1'],
                     ['quick', '--core-workers', '0']):
            with self.subTest(args=args):
                result = subprocess.run([sys.executable, str(SCRIPT), *args],
                                        capture_output=True, text=True, check=False)
                self.assertEqual(result.returncode, 2)
                self.assertNotIn('Evidence:', result.stdout)

    def test_no_mode_shows_help_without_starting_verification(self):
        result = subprocess.run([sys.executable, str(SCRIPT)], capture_output=True, text=True)
        self.assertEqual(result.returncode, 0)
        self.assertNotIn('Evidence:', result.stdout)

    def test_focused_python_retains_evidence_and_rejects_zero_selection(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            (root/'scripts').mkdir()
            shutil.copy2(SCRIPT, root/'scripts/verify.py')
            shutil.copy2(SCRIPT.with_name('dev_context.py'), root/'scripts/dev_context.py')
            shutil.copy2(SCRIPT.with_name('proof_receipt.py'), root/'scripts/proof_receipt.py')
            # Match the real checkout: generated evidence/locks are not source.
            # Windows byte-range locking prevents hashing the held .lock file.
            (root/'.gitignore').write_text('artifacts/\nevidence/\n')
            subprocess.run(['git', 'init', '-b', 'main', str(root)], check=True, capture_output=True)
            subprocess.run(['git', '-C', str(root), 'add', 'scripts', '.gitignore'], check=True)
            subprocess.run(['git', '-C', str(root), '-c', 'user.name=Fixture',
                            '-c', 'user.email=fixture@example.invalid', 'commit', '-m', 'baseline'],
                           check=True, capture_output=True)
            fixture = root / 'test_selected.py'
            fixture.write_text('def test_real_output(tmp_path):\n    p = tmp_path / "result"\n    p.write_bytes(b"output")\n    assert p.read_bytes() == b"output"\n')
            output = root / 'evidence'
            command = [sys.executable, str(root/'scripts/verify.py'), 'python', '--python-test',
                       str(fixture) + '::test_real_output', '--output', str(output)]
            result = subprocess.run(command, capture_output=True, text=True)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            summary = json.loads((output/'summary.json').read_text())
            self.assertEqual(summary['checks'][-1]['executed'], 1)
            self.assertTrue(summary['source']['fingerprint'])
            command[4] = str(fixture) + '::missing_test'
            result = subprocess.run(command, capture_output=True, text=True)
            self.assertNotEqual(result.returncode, 0)
            summary = json.loads((output/'summary.json').read_text())
            self.assertTrue(any(x['status'] == 'failed' for x in summary['checks']))


if __name__ == '__main__':
    unittest.main()
