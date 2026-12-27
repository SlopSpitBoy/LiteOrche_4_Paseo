import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'skills' / 'orche' / 'scripts'))
from liteorche.platform_compat import acquire_lock, atomic_write_json, is_locked, terminate_process_tree
from liteorche.providers.base import Capabilities, Event, ProviderAdapter
from liteorche.runtime import (COMPLETED, CRASHED, RUNNING, STARTING, TERMINAL_STATES,
                               RETRY_WITH_APPROVAL, WAITING_INPUT, WAITING_PERMISSION,
                               WorkerStore, runtime_root)


class CoreTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.store = WorkerStore(self.root, 'run-1', 'worker-1')

    def test_lock(self):
        path = self.store.lock_path
        with acquire_lock(path) as handle:
            identity = path.stat()
            self.assertFalse(os.get_inheritable(handle.fileno()))
            self.assertTrue(is_locked(path))
            with self.assertRaises(BlockingIOError):
                acquire_lock(path)
        self.assertFalse(is_locked(path))
        with acquire_lock(path, blocking=True):
            self.assertTrue(os.path.samestat(identity, path.stat()))

    def test_atomic_write(self):
        path = self.root / 'nested' / 'data.json'
        atomic_write_json(path, {'old': True})
        atomic_write_json(path, {'new': '한글'})
        with self.assertRaises(TypeError):
            atomic_write_json(path, {'invalid': object()})
        self.assertEqual(json.loads(path.read_text(encoding='utf-8')), {'new': '한글'})
        self.assertEqual(list(path.parent.iterdir()), [path])

    def test_root_and_ids(self):
        with patch.dict(os.environ, LITEORCHE_HOME=str(self.root)):
            self.assertEqual(runtime_root(), self.root)
            self.assertEqual(runtime_root(self.root / 'other'), self.root / 'other')
        with self.assertRaises(ValueError):
            WorkerStore(self.root, '..', 'worker')
        self.store.write_state(dict(status=STARTING, session_id='s', attempt_id='a'))
        self.assertEqual(self.store.read_state(), dict(status=STARTING, run_id='run-1',
                         worker_id='worker-1', session_id='s', attempt_id='a'))

    def test_liveness(self):
        store = self.store
        self.assertIsNone(store.check_liveness())
        with acquire_lock(store.lock_path):
            store.write_state(dict(status=RUNNING))
            self.assertEqual(store.check_liveness(), RUNNING)
        self.assertEqual(store.check_liveness(), CRASHED)
        self.assertEqual(store.read_state()['status'], RUNNING)
        for status in TERMINAL_STATES | {WAITING_INPUT, RETRY_WITH_APPROVAL}:
            store.write_state(dict(status=status))
            self.assertEqual(store.check_liveness(), status)

    def test_terminal_updates_are_ignored(self):
        for status in TERMINAL_STATES:
            self.store.write_state(dict(status=status, attempt_id='a'))
            before = self.store.read_state()
            def late_update(current):
                self.assertTrue(is_locked(self.store.worker_dir / 'state.lock'))
                return dict(current, status=RUNNING)
            self.assertEqual(self.store.update_state(late_update), before)
            self.assertEqual(self.store.read_state(), before)

    def test_events(self):
        store = self.store
        self.assertEqual(store.read_events(), [])
        events = [{'type': 'MESSAGE', 'data': {'text': 'one\ntwo'}}, {'type': COMPLETED}]
        for event in events:
            store.append_event(event)
        self.assertEqual(store.read_events(), events)
        self.assertEqual(store.read_events(tail=1), events[-1:])
        self.assertEqual(store.read_events(tail=0), [])

    def test_append_after_partial_event(self):
        store = self.store
        store.events_path.write_bytes(b'{"n":1}\n{"n":')
        store.append_event({'n': 2})
        self.assertEqual(store.read_events(), [{'n': 1}, {'n': 2}])
        self.assertEqual(store.read_events(tail=2), store.read_events())

    def test_terminate_exited_process(self):
        if os.name == 'nt':
            error = subprocess.CalledProcessError(128, 'taskkill')
            with patch('subprocess.run', side_effect=error):
                terminate_process_tree(123)
        else:
            with patch('os.killpg', side_effect=ProcessLookupError):
                terminate_process_tree(123)

    @patch('os.name', 'nt')
    def test_taskkill_errors(self):
        for code in (128, 5):
            error = subprocess.CalledProcessError(code, 'taskkill')
            with patch('subprocess.run', side_effect=error):
                if code == 128:
                    terminate_process_tree(123)
                else:
                    with self.assertRaises(subprocess.CalledProcessError):
                        terminate_process_tree(123)

    @unittest.skipIf(os.name == 'nt', 'Requires POSIX process groups')
    def test_terminate_detached_child(self):
        proc = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'],
                                start_new_session=True)
        try:
            terminate_process_tree(proc.pid)
            self.assertLess(proc.wait(timeout=5), 0)
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.wait()

    def test_stale_permission_response(self):
        store = self.store
        for attempt in ('a', 'b'):
            store.write_state(dict(status=WAITING_PERMISSION, attempt_id=attempt))
            store.write_permission_request('0', {})
        with self.assertRaises(ValueError):
            store.write_permission_response('0', 'allow', attempt_id='a')
        self.assertIsNone(store.consume_permission_response('0'))
        store.write_permission_response('0', 'deny', attempt_id='b')
        self.assertEqual(store.consume_permission_response('0')['decision'], 'deny')

    def test_permission_per_attempt(self):
        store = self.store
        for attempt, decision in [('a', 'allow'), ('b', 'deny')]:
            store.write_state(dict(status=WAITING_PERMISSION, attempt_id=attempt))
            self.assertIsNone(store.consume_permission_response('0'))
            store.write_permission_request('0', {})
            store.write_permission_response('0', decision, attempt_id=attempt)
            with self.assertRaises(FileExistsError):
                store.write_permission_request('0', {})
        self.assertEqual(store.consume_permission_response('0')['decision'], 'deny')
        store.write_state(dict(status=WAITING_PERMISSION, attempt_id='a'))
        self.assertEqual(store.consume_permission_response('0')['decision'], 'allow')

    def test_permission_once(self):
        store = self.store
        store.write_permission_request('q1', {'tool': 'read'})
        self.assertIsNone(store.consume_permission_response('q1'))
        store.write_permission_response('q1', 'allow', attempt_id=None)
        path = store.control_dir / 'perm-q1.res.json'
        record = json.loads(path.read_text(encoding='utf-8'))
        self.assertEqual(store.consume_permission_response('q1')['decision'], 'allow')
        self.assertFalse(path.exists())
        atomic_write_json(path, record)
        self.assertIsNone(store.consume_permission_response('q1'))
        with self.assertRaises(FileExistsError):
            store.write_permission_response('q1', 'allow', attempt_id=None)
        with self.assertRaises(FileExistsError):
            store.write_permission_request('q1', {})

    def test_permission_binding(self):
        store = self.store
        store.write_state(dict(status=WAITING_PERMISSION, attempt_id='a'))
        store.write_permission_request('q1', {})
        store.write_permission_response('q1', 'deny', attempt_id='a')
        path = store.control_dir / 'a' / 'perm-q1.res.json'
        original = json.loads(path.read_text(encoding='utf-8'))
        for key in ('run_id', 'worker_id', 'req_id'):
            with self.subTest(key=key):
                atomic_write_json(path, {**original, key: 'wrong'})
                with self.assertRaises(ValueError):
                    store.consume_permission_response('q1')
        atomic_write_json(path, original)
        store.write_state(dict(status=WAITING_PERMISSION, attempt_id='b'))
        store.write_permission_request('q1', {})
        atomic_write_json(store.control_dir / 'b' / path.name, original)
        with self.assertRaises(ValueError):
            store.consume_permission_response('q1')

    def test_adapter_contract(self):
        caps = Capabilities(supports_resume=True, approval_scope='sandbox')
        self.assertTrue(caps.supports_resume)
        self.assertFalse(caps.supports_live_permission)
        with self.assertRaises(ValueError):
            Capabilities(approval_scope='all')
        with self.assertRaises(TypeError):
            Capabilities(supports_resume='yes')
        self.assertTrue(Event('MESSAGE', {'text': 'hello'}).ts)
        with self.assertRaises(ValueError):
            Event('OTHER')
        with self.assertRaises(TypeError):
            Event('MESSAGE', [])
        with self.assertRaises(TypeError):
            ProviderAdapter()


if __name__ == '__main__':
    unittest.main()
