import json
import os
from pathlib import Path
import signal
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'skills' / 'orche' / 'scripts'))
from liteorche.platform_compat import acquire_lock
from liteorche.providers.base import Capabilities, Event, ProviderAdapter
from liteorche.runtime import (CANCELLED, COMPLETED, CRASHED, FAILED, RETRY_WITH_APPROVAL, RUNNING,
                               STARTING, WAITING_INPUT, WAITING_PERMISSION, WorkerStore)
from liteorche.supervisor import (cancel_worker, launch_detached_supervisor, run_supervisor,
                                  wait_worker)

SCRIPTS_DIR = Path(__file__).resolve().parents[1] / 'skills' / 'orche' / 'scripts'
SUPERVISOR_PATH = SCRIPTS_DIR / 'liteorche' / 'supervisor.py'


class FakeAdapter(ProviderAdapter):
    def __init__(self, live=False, scope='command'):
        self._caps = Capabilities(supports_live_permission=live, approval_scope=scope)

    @property
    def name(self):
        return 'fake'

    @property
    def capabilities(self):
        return self._caps

    def build_launch_cmd(self, prompt, **options):
        return []

    def build_resume_cmd(self, session_id, prompt, **options):
        return []

    def parse_line(self, line):
        payload = json.loads(line)
        kind = payload.get('kind')
        if kind == 'session':
            return [Event('SESSION_STARTED', {'session_id': payload['session_id']})]
        if kind == 'message':
            return [Event('MESSAGE', {'text': payload['text']})]
        if kind == 'permission':
            data = {k: v for k, v in payload.items() if k != 'kind'}
            return [Event('PERMISSION_REQUEST', data)]
        if kind == 'completed':
            return [Event('COMPLETED', payload)]
        if kind == 'usage':
            data = {k: v for k, v in payload.items() if k != 'kind'}
            return [Event('USAGE', data)]
        return [Event('MESSAGE', {'text': line})]

    def format_user_message(self, prompt):
        return json.dumps({'text': prompt})

    def format_permission_response(self, req_id, decision, updated_input=None):
        return '%s %s' % (decision.upper(), req_id)


NORMAL_CLI = """
import json, sys
def emit(obj):
    sys.stdout.write(json.dumps(obj) + '\\n')
    sys.stdout.flush()
prompt = sys.stdin.readline().rstrip('\\n')
emit({'kind': 'session', 'session_id': 'sess-1'})
emit({'kind': 'message', 'text': 'echo:' + prompt})
if sys.stdin.readline() != '':
    sys.exit(7)
emit({'kind': 'usage', 'input_tokens': 10, 'output_tokens': 5,
      'cached_tokens': None, 'reasoning_tokens': None, 'cost_usd': 0.01})
sys.exit(0)
"""

LIVE_CLI = """
import json, sys
def emit(obj):
    sys.stdout.write(json.dumps(obj) + '\\n')
    sys.stdout.flush()
prompt = sys.stdin.readline().rstrip('\\n')
emit({'kind': 'session', 'session_id': 'sess-live'})
emit({'kind': 'permission', 'req_id': 'p1', 'tool': 'bash', 'command': 'ls'})
response = sys.stdin.readline().strip()
emit({'kind': 'message', 'text': 'response:' + response})
if response.startswith('ALLOW'):
    emit({'kind': 'usage', 'input_tokens': 3, 'output_tokens': 4, 'cost_usd': 0.0})
    sys.exit(0)
sys.exit(5)
"""

UNSUPPORTED_CLI = """
import json, sys
def emit(obj):
    sys.stdout.write(json.dumps(obj) + '\\n')
    sys.stdout.flush()
sys.stdin.readline()
emit({'kind': 'session', 'session_id': 'sess-u'})
emit({'kind': 'permission', 'req_id': 'p1', 'tool': 'bash'})
line = sys.stdin.readline()
if line == '':
    sys.exit(3)
sys.exit(0)
"""

SLEEP_CLI = """
import json, sys, time
def emit(obj):
    sys.stdout.write(json.dumps(obj) + '\\n')
    sys.stdout.flush()
sys.stdin.readline()
emit({'kind': 'session', 'session_id': 'sess-sleep'})
time.sleep(60)
"""

ADAPTER_MODULE = """
import json
from liteorche.providers.base import Capabilities, Event, ProviderAdapter


class Adapter(ProviderAdapter):
    @property
    def name(self):
        return 'fake-detached'

    @property
    def capabilities(self):
        return Capabilities(supports_live_permission=False, approval_scope='command')

    def build_launch_cmd(self, prompt, **options):
        return []

    def build_resume_cmd(self, session_id, prompt, **options):
        return []

    def parse_line(self, line):
        payload = json.loads(line)
        kind = payload.get('kind')
        if kind == 'session':
            return [Event('SESSION_STARTED', {'session_id': payload['session_id']})]
        if kind == 'message':
            return [Event('MESSAGE', {'text': payload['text']})]
        return [Event('MESSAGE', {'text': line})]

    def format_permission_response(self, req_id, decision, updated_input=None):
        return None
"""


class SupervisorTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.store = WorkerStore(self.root, 'run-1', 'worker-1')

    def test_module_target_ignores_same_named_project_file(self):
        config = self._write('launch.json', '{"attempt_id":"a"}')
        self._write('liteorche.supervisor', 'raise AssertionError')
        cwd = os.getcwd()
        self.addCleanup(os.chdir, cwd)
        os.chdir(self.root)
        with patch('liteorche.supervisor.detached_popen') as spawn:
            launch_detached_supervisor(sys.executable, 'liteorche.supervisor', config, self.store)
        self.assertEqual(spawn.call_args.args[0],
                         [sys.executable, '-m', 'liteorche.supervisor', str(config)])

    def _write(self, name, text):
        path = self.root / name
        path.write_text(text, encoding='utf-8')
        return path

    def _start(self, adapter, cli, prompt, attempt_id, **kwargs):
        errors = []

        def target():
            try:
                run_supervisor(self.store, adapter, [sys.executable, str(cli)], prompt,
                               str(self.root), attempt_id, **kwargs)
            except BaseException as exc:
                errors.append(exc)

        thread = threading.Thread(target=target, daemon=True)
        thread.start()
        self.addCleanup(lambda: thread.join(timeout=5))
        return thread, errors

    def _wait_status(self, expected, timeout=10.0):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            state = self.store.read_state()
            if state.get('status') == expected:
                return state
            time.sleep(0.02)
        self.fail('status did not reach %s: %r' % (expected, self.store.read_state()))

    def test_normal_completion(self):
        cli = self._write('normal_cli.py', NORMAL_CLI)
        usage_root = self.root / 'home'
        thread, errors = self._start(FakeAdapter(), cli, 'hello', 'att-1',
                                     usage_root=usage_root, provider_name='fake', model='m1',
                                     poll_interval=0.02)
        state = wait_worker(self.store, timeout=10, poll_interval=0.02)
        thread.join(timeout=10)
        self.assertFalse(thread.is_alive())
        self.assertEqual(errors, [])
        self.assertEqual(state['status'], COMPLETED)
        self.assertEqual(state['session_id'], 'sess-1')
        self.assertEqual(state['last_message'], 'echo:hello')
        self.assertEqual(state['usage']['input_tokens'], 10)
        events = self.store.read_events()
        types = [event['type'] for event in events]
        self.assertIn('SESSION_STARTED', types)
        self.assertIn('MESSAGE', types)
        self.assertIn('USAGE', types)
        ledger = usage_root / 'usage' / 'run-1-worker-1-att-1.json'
        self.assertTrue(ledger.exists())
        record = json.loads(ledger.read_text(encoding='utf-8'))
        self.assertEqual(record['input_tokens'], 10)
        self.assertEqual(record['output_tokens'], 5)
        self.assertEqual(record['provider'], 'fake')
        self.assertEqual(record['model'], 'm1')

    def test_live_permission_approval(self):
        cli = self._write('live_cli.py', LIVE_CLI)
        usage_root = self.root / 'home'
        thread, errors = self._start(FakeAdapter(live=True, scope='command'), cli, 'hi',
                                     'att-2', usage_root=usage_root, poll_interval=0.02,
                                     permission_timeout=10, live_permission=True)
        state = wait_worker(self.store, timeout=10, poll_interval=0.02)
        self.assertEqual(state['status'], WAITING_PERMISSION)
        events = self.store.read_events()
        requests = [e for e in events if e['type'] == 'PERMISSION_REQUEST']
        self.assertEqual(len(requests), 1)
        self.assertEqual(requests[0]['data']['req_id'], 'p1')
        self.store.write_permission_response('p1', 'allow', attempt_id='att-2')
        thread.join(timeout=10)
        self.assertFalse(thread.is_alive())
        self.assertEqual(errors, [])
        final = self.store.read_state()
        self.assertEqual(final['status'], COMPLETED)
        messages = [e['data']['text'] for e in self.store.read_events()
                    if e['type'] == 'MESSAGE']
        self.assertIn('response:ALLOW p1', messages)
        ledger = usage_root / 'usage' / 'run-1-worker-1-att-2.json'
        self.assertTrue(ledger.exists())

    def test_plain_prompt_closes_stdin_even_with_live_capability(self):
        cli = self._write('plain.py', NORMAL_CLI)
        thread, errors = self._start(FakeAdapter(live=True), cli, 'plain', 'plain',
                                     usage_root=self.root, poll_interval=0.02)
        thread.join(timeout=5)
        self.assertFalse(thread.is_alive())
        self.assertEqual(errors, [])
        state = self.store.read_state()
        self.assertEqual(state['status'], COMPLETED)
        self.assertEqual(state['last_message'], 'echo:plain')

    def test_live_completion_closes_stdin_and_preserves_permission_types(self):
        cli = self._write('live.py', '''
import json, sys
assert json.loads(sys.stdin.readline()) == {'text': 'live'}
print(json.dumps({'kind': 'permission', 'request_id': 0, 'tool_input': {'x': 1}}), flush=True)
assert sys.stdin.readline().strip() == 'ALLOW 0'
print(json.dumps({'kind': 'completed'}), flush=True)
assert sys.stdin.read() == ''
''')
        adapter = FakeAdapter(live=True)
        with patch.object(adapter, 'format_permission_response',
                          wraps=adapter.format_permission_response) as reply:
            thread, errors = self._start(adapter, cli, 'live', 'live', live_permission=True,
                                         poll_interval=0.02, permission_timeout=5)
            self._wait_status(WAITING_PERMISSION)
            req = self.store.control_dir / 'live' / 'perm-0.req.json'
            self.assertEqual(json.loads(req.read_text(encoding='utf-8'))['raw_request_id'], 0)
            self.store.write_permission_response('0', 'allow', attempt_id='live')
            thread.join(timeout=5)
            self.assertFalse(thread.is_alive())
            self.assertEqual(errors, [])
            reply.assert_called_once_with(0, 'allow', {'x': 1})
            self.assertEqual(self.store.read_state()['status'], COMPLETED)

    def test_completion_flags_override_zero_exit(self):
        for data, expected in [({'is_error': True}, FAILED),
                               ({'permission_denials': [{'tool': 'read'}]}, RETRY_WITH_APPROVAL)]:
            with self.subTest(expected=expected):
                line = json.dumps(dict(data, kind='completed'))
                cli = self._write('result.py', 'print(%r)' % line)
                final = run_supervisor(self.store, FakeAdapter(), [sys.executable, str(cli)],
                                       'hi', self.root, expected, poll_interval=0.02)
                self.assertEqual(final['returncode'], 0)
                self.assertEqual(final['status'], expected)
                self.assertEqual(wait_worker(self.store, timeout=1), final)
                self.assertEqual(self.store.read_state(), final)

    @patch('liteorche.supervisor.terminate_process_tree')
    def test_cancel_skips_finished_and_unlocked_workers(self, terminate):
        for status in (COMPLETED, FAILED, CANCELLED, CRASHED, RETRY_WITH_APPROVAL, RUNNING):
            self.store.write_state(dict(status=status, pid=123))
            before = self.store.read_state()
            self.assertEqual(cancel_worker(self.store), before)
            self.assertEqual(self.store.read_state(), before)
        terminate.assert_not_called()

    @patch('liteorche.supervisor.terminate_process_tree')
    def test_cancel_waiting_input_never_signals_saved_pid(self, terminate):
        for locked in (False, True):
            self.store.write_state(dict(status=WAITING_INPUT, pid=123))
            if locked:
                with acquire_lock(self.store.lock_path):
                    cancel_worker(self.store)
            else:
                cancel_worker(self.store)
            self.assertEqual(self.store.read_state()['status'], CANCELLED)
        terminate.assert_not_called()

    def test_cancel_persists_before_termination_error(self):
        def terminate(pid):
            self.assertEqual(self.store.read_state()['status'], CANCELLED)
            raise PermissionError()
        with acquire_lock(self.store.lock_path), patch(
                'liteorche.supervisor.terminate_process_tree', side_effect=terminate) as kill:
            self.store.write_state(dict(status=RUNNING, pid=123))
            self.assertEqual(cancel_worker(self.store)['status'], CANCELLED)
            self.assertEqual(cancel_worker(self.store)['status'], CANCELLED)
            kill.assert_called_once_with(123)

    def test_unsupported_permission_denied(self):
        cli = self._write('unsupported_cli.py', UNSUPPORTED_CLI)
        thread, errors = self._start(FakeAdapter(live=False, scope='sandbox'), cli, 'hi',
                                     'att-3', poll_interval=0.02, permission_timeout=1)
        thread.join(timeout=10)
        self.assertFalse(thread.is_alive())
        self.assertEqual(errors, [])
        final = self.store.read_state()
        self.assertEqual(final['status'], RETRY_WITH_APPROVAL)
        self.assertEqual(final['approval_scope'], 'sandbox')
        denials = [e for e in self.store.read_events() if e['type'] == 'PERMISSION_DENIED']
        self.assertEqual(len(denials), 1)
        self.assertEqual(denials[0]['data']['req_id'], 'p1')
        self.assertEqual(denials[0]['data']['decision'], 'deny')
        self.assertEqual(denials[0]['data']['approval_scope'], 'sandbox')

    @unittest.skipIf(os.name == 'nt', 'Requires POSIX signals')
    def test_sigkill_child_detected_as_crashed(self):
        cli = self._write('sleep_cli.py', SLEEP_CLI)
        thread, errors = self._start(FakeAdapter(), cli, 'hi', 'att-4', poll_interval=0.02)
        state = self._wait_status(RUNNING)
        os.kill(state['pid'], signal.SIGKILL)
        thread.join(timeout=10)
        self.assertFalse(thread.is_alive())
        self.assertEqual(errors, [])
        self.assertEqual(self.store.read_state()['status'], CRASHED)

    def test_wait_worker_detects_crashed_supervisor(self):
        self.store.write_state({'status': RUNNING, 'pid': 999999})
        state = wait_worker(self.store, timeout=1, poll_interval=0.02)
        self.assertEqual(state['status'], CRASHED)
        self.assertEqual(self.store.read_state()['status'], CRASHED)

    def test_wait_worker_timeout(self):
        lock = acquire_lock(self.store.lock_path)
        try:
            self.store.write_state({'status': STARTING})
            with self.assertRaises(TimeoutError):
                wait_worker(self.store, timeout=0.15, poll_interval=0.02)
        finally:
            lock.close()

    @patch('liteorche.supervisor.detached_popen')
    def test_retry_waits_for_current_attempt(self, spawn):
        config = self._write('config.json', json.dumps({'attempt_id': 'new'}))
        spawn.return_value.poll.return_value = None
        for status in (RUNNING, COMPLETED):
            states = [dict(attempt_id='old', status=COMPLETED),
                      dict(attempt_id='old', status=STARTING),
                      dict(attempt_id='new', status=status)]
            with patch.object(self.store, 'read_state', side_effect=states) as read:
                proc = launch_detached_supervisor(sys.executable, SUPERVISOR_PATH,
                                                  config, self.store)
                self.assertIs(proc, spawn.return_value)
                self.assertEqual(read.call_count, 3)

    def test_detached_supervisor_cancel_worker(self):
        cli = self._write('sleep_cli.py', SLEEP_CLI)
        self._write('fake_adapter.py', ADAPTER_MODULE)
        config_path = self._write('config.json', json.dumps({
            'store': {'root': str(self.root), 'run_id': 'run-1', 'worker_id': 'worker-1'},
            'adapter': 'fake_adapter:Adapter',
            'cmd': [sys.executable, str(cli)],
            'prompt': 'hi',
            'cwd': str(self.root),
            'attempt_id': 'att-5',
            'usage_root': str(self.root / 'home'),
            'poll_interval': 0.02,
        }))
        old_pythonpath = os.environ.get('PYTHONPATH', '')
        pythonpath = os.pathsep.join(
            part for part in (str(self.root), str(SCRIPTS_DIR), old_pythonpath) if part)
        with patch.dict(os.environ, {'PYTHONPATH': pythonpath}):
            proc = launch_detached_supervisor(sys.executable, SUPERVISOR_PATH, config_path,
                                              self.store, ready_timeout=15)
        self.addCleanup(self._cleanup_proc, proc)
        state = self.store.read_state()
        self.assertEqual(state['status'], RUNNING)
        self.assertIsInstance(state['pid'], int)
        cancel_worker(self.store)
        final = self.store.read_state()
        self.assertEqual(final['status'], CANCELLED)
        self.assertEqual(wait_worker(self.store, timeout=5, poll_interval=0.02)['status'],
                         CANCELLED)
        proc.wait(timeout=10)
        self.assertEqual(self.store.read_state()['status'], CANCELLED)

    def _cleanup_proc(self, proc):
        if proc.poll() is None:
            try:
                proc.kill()
            except OSError:
                pass
            try:
                proc.wait(timeout=5)
            except Exception:
                pass


if __name__ == '__main__':
    unittest.main()
