"""Management-only lifecycle and authority boundaries, without an iPad or LINE."""
import contextlib
import hashlib
import importlib.util
import io
import json
from pathlib import Path
import plistlib
import re
import subprocess
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]


def load(name):
    spec = importlib.util.spec_from_file_location(name, ROOT / 'tools' / (name + '.py'))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


manager = load('manage_ipad')
probe = load('management_probe')


class ManagementProbeTests(unittest.TestCase):
    def setUp(self):
        signals = patch.object(probe.signal, 'signal')
        signals.start()
        self.addCleanup(signals.stop)
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.base = self.root / 'las-management-fixture'

    def prepared(self):
        probe.prepare(self.base)
        with patch.object(probe.time, 'time', return_value=1000):
            probe.arm(self.base)

    def events(self):
        return [json.loads(x)['event'] for x in (self.base / 'management.jsonl').read_text().splitlines()]

    def test_management_package_has_no_runtime_delivery_helper_or_profile(self):
        out = self.root / 'kit'
        result = manager.package(ROOT, out, management_only=True)
        files = manager.manifest(out, management_only=True)
        self.assertEqual(result['packaged_files'], 3)
        self.assertEqual(set(files), {'tools/management_probe.py', 'tools/observe_line_db.py', 'tools/root_bootstrap.py'})
        with self.assertRaisesRegex(manager.ManagementError, 'trial_helper'):
            manager.manifest(out)
        with self.assertRaisesRegex(manager.ManagementError, 'new_private_package'):
            manager.package(ROOT, out, management_only=True)

    def test_fresh_base_and_no_old_state_changes(self):
        old = self.root / 'old-queue'
        old.write_bytes(b'preserve old ACK and queue')
        probe.prepare(self.base)
        before = (self.base / 'plan.json').read_bytes()
        with self.assertRaisesRegex(RuntimeError, 'new_management_base'):
            probe.prepare(self.base)
        self.assertEqual((self.base / 'plan.json').read_bytes(), before)
        self.assertEqual(old.read_bytes(), b'preserve old ACK and queue')
        self.assertFalse((self.base / 'config').exists())
        self.assertFalse((self.base / 'state').exists())
        self.assertEqual(probe.status(self.base)['external_send'], False)

    def test_pc_rejects_line_actions_cross_mode_base_and_repeated_ambiguous_start(self):
        cfg = {'destination': 'mobile@fixture.invalid'}
        journal = self.root / 'journal.json'
        base = '/var/mobile/las-management-fixture'
        for action in ('launch-line', 'post-unlock-once'):
            with self.assertRaisesRegex(manager.ManagementError, 'no_line_action'):
                manager.control(cfg, action, 'management-fixture', journal, base=base,
                                management_only=True, transport=lambda *_: self.fail('must not connect'))
        with self.assertRaisesRegex(manager.ManagementError, 'invalid_trial_base'):
            manager.control(cfg, 'start', 'management-fixture', journal, management_only=True,
                            transport=lambda *_: self.fail('must not connect'))
        calls = []
        def lost(_, request):
            calls.append(request)
            raise manager.ManagementError('synthetic_lost_response')
        with self.assertRaisesRegex(manager.ManagementError, 'lost_response'):
            manager.control(cfg, 'start', 'management-fixture', journal, base=base,
                            management_only=True, transport=lost)
        with self.assertRaisesRegex(manager.ManagementError, 'already_attempted'):
            manager.control(cfg, 'start', 'management-fixture', journal, base=base,
                            management_only=True, transport=lost)
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0]['mode'], 'management-only')
        self.assertNotIn('baseline', calls[0])

    def test_worker_emits_no_extra_tick_after_wall_clock_expiry_on_resume(self):
        self.prepared()
        with patch.object(probe.time, 'monotonic', return_value=0), \
             patch.object(probe.time, 'time', side_effect=[1001, 1040]), \
             patch.object(probe.time, 'sleep'):
            probe.worker(self.base)
        self.assertEqual(self.events().count('heartbeat'), 1)
        self.assertEqual(probe.read_json(self.base / 'worker-finished.json')['reason'], 'deadline')

    def test_cooperative_stop_is_independent_of_deadline(self):
        self.prepared()
        with patch.object(probe.time, 'monotonic', return_value=0), \
             patch.object(probe.time, 'time', return_value=1001), \
             patch.object(probe.time, 'sleep', side_effect=lambda _: probe.stop(self.base)):
            probe.worker(self.base)
        self.assertEqual(self.events().count('heartbeat'), 1)
        self.assertEqual(probe.read_json(self.base / 'worker-finished.json')['reason'], 'stop_requested')

    def test_late_supervisor_never_launches_worker_and_same_run_cannot_restart(self):
        self.prepared()
        with patch.object(probe.time, 'time', return_value=1046), \
             patch.object(probe.subprocess, 'Popen', side_effect=AssertionError('expired run must not spawn')):
            probe.supervise(self.base)
        self.assertEqual(probe.status(self.base)['finished']['reason'], 'hard_deadline')
        self.assertNotIn('heartbeat', self.events())
        with self.assertRaises(FileExistsError):
            probe.supervise(self.base)
        with self.assertRaisesRegex(RuntimeError, 'already_claimed_or_stopped'):
            probe.arm(self.base)

    def test_supervisor_stops_hung_child_with_bounded_grace(self):
        self.prepared()
        class Child:
            returncode = None
            calls = []
            def poll(self): return self.returncode
            def terminate(self): self.calls.append('terminate')
            def kill(self): self.calls.append('kill'); self.returncode = -9
            def wait(self, timeout):
                self.calls.append(('wait', timeout))
                if self.returncode is None: raise subprocess.TimeoutExpired('synthetic', timeout)
                return self.returncode
        child = Child()
        with patch.object(probe.time, 'time', side_effect=[1001, 1046]), \
             patch.object(probe.time, 'monotonic', return_value=0), \
             patch.object(probe.subprocess, 'Popen', return_value=child):
            probe.supervise(self.base)
        self.assertEqual(child.calls, ['terminate', ('wait', 2), 'kill', ('wait', 2)])
        self.assertEqual(probe.status(self.base)['finished']['reason'], 'hard_deadline')

    def root_action(self, action, *, mode=True):
        spec_path = self.base / 'worker.plist'
        request = {'action': action, 'source': str(spec_path),
                   'label': 'com.sat0t.line-auto-sync.management-fixture',
                   'sha256': hashlib.sha256(spec_path.read_bytes()).hexdigest()}
        if mode: request['mode'] = 'management-only'
        native_root = self.root / 'native-root'
        native_root.mkdir(exist_ok=True)
        # Only native UID, the fixed root file, and temporary filesystem paths
        # are substituted; execute the actual allowlist and stop implementation.
        code = manager.ROOT_ACTION.replace(
            "secure_root_file(pathlib.Path('/var/root/las-managed-control.py'),0o600)", 'None')
        code = code.replace("if os.getuid()!=0:", 'if False:')
        code = code.replace("r'/var/mobile/las-'", repr(re.escape(self.root.as_posix()) + '/las-'))
        code = code.replace('str(source))', 'source.as_posix())')
        code = code.replace("pathlib.Path('/var/root')", 'pathlib.Path(' + repr(str(native_root)) + ')')
        calls = []
        def native(args, **kwargs):
            calls.append(args)
            if 'print' in args:
                return subprocess.CompletedProcess(args, 1, b'', b'Could not find service')
            return subprocess.CompletedProcess(args, 0, b'', b'')
        with patch('sys.stdin', io.StringIO(json.dumps(request))), \
             contextlib.redirect_stdout(io.StringIO()) as output, \
             patch('subprocess.run', side_effect=native):
            exec(compile(code, '<management-root-fixture>', 'exec'), {})
        return json.loads(output.getvalue()), calls

    def test_root_management_allowlist_rejects_delivery_argv_and_mode_confusion(self):
        self.prepared()
        result, _ = self.root_action('install')
        self.assertTrue(result['installed'])
        with self.assertRaisesRegex(RuntimeError, 'invalid_source'):
            self.root_action('status', mode=False)
        path = self.base / 'worker.plist'
        spec = plistlib.loads(path.read_bytes())
        spec['ProgramArguments'][1] = str(self.base / 'tools/keep_lock_delivery.py')
        path.write_bytes(plistlib.dumps(spec))
        with self.assertRaisesRegex(RuntimeError, 'unexpected_job_program'):
            self.root_action('start')

    def test_root_start_uses_original_window_and_stop_survives_changed_helper(self):
        self.prepared()
        self.root_action('install')
        with patch('time.time', return_value=1001):
            result, calls = self.root_action('start')
        self.assertTrue(result['started'])
        self.assertEqual(sum('bootstrap' in x for x in calls), 1)
        with patch('time.time', return_value=1046), self.assertRaisesRegex(RuntimeError, 'window_not_current'):
            self.root_action('start')
        (self.base / 'tools/management_probe.py').write_text('# changed fixture\n')
        result, calls = self.root_action('stop')
        self.assertTrue(result['unregistered_in_checked_domains'])
        self.assertEqual(sum('bootout' in x for x in calls), 2)
        self.assertEqual(sum('print' in x for x in calls), 2)


if __name__ == '__main__':
    unittest.main()
