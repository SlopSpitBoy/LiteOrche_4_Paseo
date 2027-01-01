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

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'skills' / 'orche-lite' / 'scripts'))
from liteorche.platform_compat import acquire_lock, detached_popen_kwargs
from liteorche.providers.codex import CodexAdapter
from liteorche.runtime import prepare_launch
from liteorche.supervisor import _redact, main, process_start_time
from liteorche.providers.base import Capabilities, Event, ProviderAdapter
from liteorche.runtime import (CANCELLED, COMPLETED, CRASHED, FAILED, RETRY_WITH_APPROVAL, RUNNING,
                               STARTING, WAITING_INPUT, WAITING_PERMISSION, WorkerStore)
from liteorche.supervisor import (cancel_worker, launch_detached_supervisor, run_supervisor,
                                  wait_worker)

SCRIPTS_DIR = Path(__file__).resolve().parents[1] / 'skills' / 'orche-lite' / 'scripts'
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

    def test_windows_hidden_console_flags(self):
        with patch.multiple('subprocess', create=True, CREATE_NO_WINDOW=0x08000000,
                            CREATE_NEW_PROCESS_GROUP=0x200, DETACHED_PROCESS=0x8), \
                patch.object(os, 'name', 'nt'):
            hidden = detached_popen_kwargs(no_window=True)
            default = detached_popen_kwargs()
        self.assertEqual(hidden['creationflags'], 0x08000000 | 0x200)
        self.assertEqual(default['creationflags'], 0x8 | 0x200)

    def test_worker_requests_hidden_console(self):
        cli = self._write('normal_cli.py', NORMAL_CLI)
        with patch('liteorche.supervisor.detached_popen_kwargs',
                   wraps=detached_popen_kwargs) as options:
            run_supervisor(self.store, FakeAdapter(), [sys.executable, str(cli)], 'hello',
                           str(self.root), 'att-1', usage_root=self.root, poll_interval=0.02)
        options.assert_called_once_with(no_window=True)

    def test_module_target_ignores_same_named_project_file(self):
        config = self._write('launch.json', '{"attempt_id":"a"}')
        self._write('liteorche.supervisor', 'raise AssertionError')
        cwd = os.getcwd()
        self.addCleanup(os.chdir, cwd)
        os.chdir(self.root)
        with patch('liteorche.supervisor.detached_popen') as spawn:
            launch_detached_supervisor(sys.executable, 'liteorche.supervisor', config, self.store)
        self.assertIs(spawn.call_args.kwargs['no_window'], True)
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

    def test_profile_home_and_adapter_default_are_independent_of_store(self):
        home = self.root / 'profiles'
        home.mkdir()
        profile = dict(provider='fake', env={'WORKER_TOKEN': 'private-value'})
        (home / 'profiles.json').write_text(json.dumps({'profiles': {'custom': profile}}),
                                            encoding='utf-8')
        spec = dict(provider='custom', cwd=str(self.root))
        for explicit in (False, True):
            with self.subTest(explicit=explicit), patch.dict(
                    os.environ, LITEORCHE_HOME=str(self.root if explicit else home)), \
                    patch.dict('liteorche.runtime.ADAPTERS', fake=FakeAdapter), \
                    patch.object(FakeAdapter, 'build_launch_cmd',
                                 side_effect=lambda *a, **kw: [sys.executable]), \
                    patch('liteorche.supervisor.run_supervisor', return_value={'status': COMPLETED}) as run:
                data = prepare_launch(self.store, 'a', 'task', spec,
                                      profile_home=home if explicit else None)
                data['store_root'] = str(self.root)
                config = self._write('launch.json', json.dumps(data))
                self.assertEqual(main([str(config)]), 0)
                self.assertEqual(run.call_args.kwargs['profile_env'], profile['env'])
                data['cmd'][0] = 'different-executable'
                config = self._write('launch.json', json.dumps(data))
                with self.assertRaisesRegex(ValueError, 'executable changed'):
                    main([str(config)])
                run.assert_called_once()

    def test_parse_and_usage_exceptions_redact_profile_env(self):
        secret = 'private-exception-value'
        script = self._write('output.py', '''
import os
print(os.environ['WORKER_TOKEN'])
print('{"kind":"usage","input_tokens":1}')
''')
        adapter = FakeAdapter()
        parse = adapter.parse_line

        def parse_line(line):
            if line == secret:
                raise ValueError('invalid: ' + line)
            return parse(line)

        with patch.object(adapter, 'parse_line', side_effect=parse_line), \
                patch('liteorche.supervisor.record_usage', side_effect=ValueError(secret)):
            run_supervisor(self.store, adapter, [sys.executable, str(script)], 'task',
                           self.root, 'a', profile_env={'WORKER_TOKEN': secret})
        errors = {e['data']['reason']: e['data'] for e in self.store.read_events()
                  if e['type'] == 'ERROR'}
        self.assertEqual(errors['parse_line_failed']['line'], '[REDACTED]')
        self.assertEqual(errors['parse_line_failed']['message'], 'invalid: [REDACTED]')
        self.assertEqual(errors['record_usage_failed']['message'], '[REDACTED]')
        self.assertNotIn(secret, self.store.events_path.read_text(encoding='utf-8'))

    def test_short_env_values_are_redacted_and_protocol_ids_preserved(self):
        env_secret = 'abcd'
        script = self._write('ids.py', '''
import json, sys
sys.stdin.readline()
print(json.dumps({'kind': 'session', 'session_id': 'sess-abcd-1'}), flush=True)
print(json.dumps({'kind': 'permission', 'request_id': 'req-abcd-1',
                  'tool_input': {'id': 'abcd', 'tok': 'abcd'}}), flush=True)
assert sys.stdin.readline().strip() == 'ALLOW req-abcd-1'
print(json.dumps({'kind': 'message', 'text': 'flag=1 secret=abcd'}), flush=True)
print(json.dumps({'kind': 'completed'}), flush=True)
''')
        profile_env = {'ENABLE_FOO': '1', 'SECRET': env_secret}
        thread, errors = self._start(FakeAdapter(live=True), script, 'ids', 'ids',
                                     live_permission=True, poll_interval=0.02,
                                     permission_timeout=5, profile_env=profile_env)
        self._wait_status(WAITING_PERMISSION)
        req_id = 'req-abcd-1'
        req_path = self.store.control_dir / 'ids' / f'perm-{req_id}.req.json'
        self.assertTrue(req_path.exists())
        req_data = json.loads(req_path.read_text(encoding='utf-8'))
        self.assertEqual(req_data['raw_request_id'], req_id)
        self.assertEqual(req_data['data']['tool_input']['id'], '[REDACTED]')
        self.assertEqual(req_data['data']['tool_input']['tok'], '[REDACTED]')
        events = self.store.read_events()
        request_event = [e for e in events if e['type'] == 'PERMISSION_REQUEST'][0]
        self.assertEqual(request_event['data']['request_id'], req_id)
        self.assertEqual(request_event['data']['tool_input']['id'], '[REDACTED]')
        self.store.write_permission_response(req_id, 'allow', attempt_id='ids')
        thread.join(timeout=5)
        self.assertFalse(thread.is_alive())
        self.assertEqual(errors, [])
        state = self.store.read_state()
        self.assertEqual(state['session_id'], 'sess-abcd-1')
        self.assertEqual(state['last_message'], 'flag=1 secret=[REDACTED]')

    def test_plain_env_values_do_not_corrupt_answer_or_protocol_ids(self):
        script = self._write('plain_env.py', '''
import json, sys
sys.stdin.readline()
print(json.dumps({'kind': 'session', 'session_id': 'sess-1'}), flush=True)
print(json.dumps({'kind': 'permission', 'request_id': 'req-1',
                  'tool_input': {'command': 'echo 1'}}), flush=True)
assert sys.stdin.readline().strip() == 'ALLOW req-1'
print(json.dumps({'kind': 'message', 'text': 'ID: S1'}), flush=True)
print(json.dumps({'kind': 'completed'}), flush=True)
''')
        thread, errors = self._start(FakeAdapter(live=True), script, 'plain', 'plain-env',
                                     live_permission=True, poll_interval=0.02,
                                     permission_timeout=5,
                                     profile_env={'DEBUG': '1', 'LOG_LEVEL': 'error'})
        self._wait_status(WAITING_PERMISSION)
        req_path = self.store.control_dir / 'plain-env' / 'perm-req-1.req.json'
        self.assertTrue(req_path.exists())
        self.assertEqual(json.loads(req_path.read_text(encoding='utf-8'))['raw_request_id'],
                         'req-1')
        self.store.write_permission_response('req-1', 'allow', attempt_id='plain-env')
        thread.join(timeout=5)
        self.assertFalse(thread.is_alive())
        self.assertEqual(errors, [])
        events = self.store.read_events()
        request_event = [e for e in events if e['type'] == 'PERMISSION_REQUEST'][0]
        self.assertEqual(request_event['data']['request_id'], 'req-1')
        self.assertEqual(request_event['data']['tool_input']['command'], 'echo 1')
        messages = [e['data']['text'] for e in events if e['type'] == 'MESSAGE']
        self.assertIn('ID: S1', messages)
        state = self.store.read_state()
        self.assertEqual(state['status'], COMPLETED)
        self.assertEqual(state['session_id'], 'sess-1')
        self.assertEqual(state['last_message'], 'ID: S1')

    def test_short_secret_key_value_and_error_id_are_redacted(self):
        secret = 'xyzw'
        script = self._write('leak.py', '''
print('leak')
''')
        adapter = FakeAdapter()
        parse = adapter.parse_line

        def parse_line(line):
            if line == 'leak':
                return [Event('ERROR', {'id': secret, 'detail': secret})]
            return parse(line)

        with patch.object(adapter, 'parse_line', side_effect=parse_line):
            run_supervisor(self.store, adapter, [sys.executable, str(script)], 'task',
                           self.root, 'leak', profile_env={'API_KEY': secret},
                           poll_interval=0.02)
        errors = [e for e in self.store.read_events() if e['type'] == 'ERROR']
        self.assertEqual(len(errors), 1)
        self.assertEqual(errors[0]['data']['id'], '[REDACTED]')
        self.assertEqual(errors[0]['data']['detail'], '[REDACTED]')
        self.assertNotIn(secret, self.store.events_path.read_text(encoding='utf-8'))

    def test_env_value_does_not_corrupt_is_error_key(self):
        script = self._write('is_error.py', '''
import json
print(json.dumps({'kind': 'completed', 'is_error': True}), flush=True)
''')
        final = run_supervisor(self.store, FakeAdapter(), [sys.executable, str(script)],
                               'task', self.root, 'is-error', poll_interval=0.02,
                               profile_env={'SECRET': 'error', 'LOG_LEVEL': 'error'})
        self.assertEqual(final['status'], FAILED)
        events = [e for e in self.store.read_events() if e['type'] == 'COMPLETED']
        self.assertEqual(len(events), 1)
        self.assertIs(events[0]['data'].get('is_error'), True)
        self.assertNotIn('is_[REDACTED]', events[0]['data'])

    def test_allow_response_uses_original_tool_input(self):
        secret = 'abcd'
        script = self._write('allow.py', '''
import json, sys
sys.stdin.readline()
print(json.dumps({'kind': 'permission', 'request_id': 'p-abcd',
                  'tool_input': {'id': 'abcd', 'command': 'echo abcd'}}), flush=True)
assert sys.stdin.readline().strip() == 'ALLOW p-abcd'
print(json.dumps({'kind': 'completed'}), flush=True)
''')
        adapter = FakeAdapter(live=True)
        with patch.object(adapter, 'format_permission_response',
                          wraps=adapter.format_permission_response) as reply:
            thread, errors = self._start(adapter, script, 'allow', 'allow',
                                         live_permission=True, poll_interval=0.02,
                                         permission_timeout=5,
                                         profile_env={'SECRET': secret})
            self._wait_status(WAITING_PERMISSION)
            req_path = self.store.control_dir / 'allow' / 'perm-p-abcd.req.json'
            req_data = json.loads(req_path.read_text(encoding='utf-8'))
            self.assertEqual(req_data['data']['tool_input']['id'], '[REDACTED]')
            self.assertEqual(req_data['data']['tool_input']['command'], 'echo [REDACTED]')
            self.store.write_permission_response('p-abcd', 'allow', attempt_id='allow')
            thread.join(timeout=5)
            self.assertFalse(thread.is_alive())
            self.assertEqual(errors, [])
            reply.assert_called_once_with('p-abcd', 'allow',
                                          {'id': 'abcd', 'command': 'echo abcd'})
        self.assertEqual(self.store.read_state()['status'], COMPLETED)

    def test_profile_env_only_reaches_worker_and_read_only_denials_do_not_retry(self):
        key = 'LITEORCHE_TEST_CREDENTIAL'
        secret = 'test-private-value'
        script = self._write('provider.py', '''
import json, os
value = os.environ['LITEORCHE_TEST_CREDENTIAL']
print(json.dumps({'type':'assistant','message':{'content':[{'type':'text','text':value}]}}))
print(json.dumps({'type':'result','permission_denials':[{'detail':value}]}))
''')
        profile = dict(provider='claude', executable=sys.executable, args=[], env={key: secret})
        profiles = self._write('profiles.json', json.dumps({'profiles': {'test': profile}}))
        spec = dict(provider='test', cwd=str(self.root), read_only=True)
        with patch.dict(os.environ, LITEORCHE_HOME=str(self.root)):
            data = prepare_launch(self.store, 'a', 'task', spec)
            data['cmd'] = [sys.executable, str(script)]
            config = self._write('launch.json', json.dumps(data))
            self.assertEqual(main([str(config)]), 0)
            self.assertNotIn(key, os.environ)
        state = self.store.read_state()
        self.assertEqual(state['status'], COMPLETED)
        self.assertEqual(state['last_message'], '[REDACTED]')
        self.assertEqual(state['supervisor_pid'], os.getpid())
        self.assertEqual(state['supervisor_start_time'], process_start_time(os.getpid()))
        self.assertIn('pid_start_time', state)
        for path in self.root.rglob('*'):
            if path.is_file() and path != profiles:
                self.assertNotIn(secret.encode(), path.read_bytes(), path)

    def test_segment_matching_keeps_max_tokens_and_plain_settings(self):
        script = self._write('plain_settings.py', '''
import json, sys
sys.stdin.readline()
print(json.dumps({'kind': 'session', 'session_id': 'sess-1'}), flush=True)
print(json.dumps({'kind': 'message', 'text': 'ID: S1 production'}), flush=True)
print(json.dumps({'kind': 'completed'}), flush=True)
''')
        thread, errors = self._start(FakeAdapter(), script, 'plain', 'plain-settings',
                                     poll_interval=0.02,
                                     profile_env={'MAX_TOKENS': '1', 'NODE_ENV': 'production'})
        thread.join(timeout=5)
        self.assertFalse(thread.is_alive())
        self.assertEqual(errors, [])
        events = self.store.read_events()
        messages = [e['data']['text'] for e in events if e['type'] == 'MESSAGE']
        self.assertIn('ID: S1 production', messages)
        state = self.store.read_state()
        self.assertEqual(state['status'], COMPLETED)
        self.assertEqual(state['last_message'], 'ID: S1 production')

    def test_secret_values_skip_pwd_config_suffixes_and_short_values(self):
        script = self._write('secret_filter.py', '''
import json, sys
sys.stdin.readline()
print(json.dumps({'kind': 'message', 'text':
                  'pwd=/tmp/work mode=oauth host=api.example path=/tmp/tokenfile '
                  'key=1 short=abc secret=valid-secret'}), flush=True)
print(json.dumps({'kind': 'completed'}), flush=True)
''')
        final = run_supervisor(self.store, FakeAdapter(), [sys.executable, str(script)],
                               'task', self.root, 'secret-filter', poll_interval=0.02,
                               profile_env={
                                   'PWD': '/tmp/work',
                                   'AUTH_MODE': 'oauth',
                                   'AUTH_HOST': 'api.example',
                                   'TOKEN_PATH': '/tmp/tokenfile',
                                   'API_KEY': '1',
                                   'SECRET': 'abc',
                                   'API_TOKEN': 'valid-secret',
                               })
        self.assertEqual(final['status'], COMPLETED)
        self.assertEqual(
            final['last_message'],
            'pwd=/tmp/work mode=oauth host=api.example path=/tmp/tokenfile '
            'key=1 short=abc secret=[REDACTED]')
        self.assertNotIn('valid-secret',
                         self.store.events_path.read_text(encoding='utf-8'))

    def test_segment_suffix_and_exact_secret_key_matching(self):
        script = self._write('secret_keys.py', '''
import json, sys
sys.stdin.readline()
print(json.dumps({'kind': 'message',
                  'text': 'a=keyvalue b=patvalue c=maxvalue d=bypassvalue e=nodevalue'}), flush=True)
print(json.dumps({'kind': 'completed'}), flush=True)
''')
        final = run_supervisor(self.store, FakeAdapter(), [sys.executable, str(script)],
                               'task', self.root, 'secret-keys', poll_interval=0.02,
                               profile_env={
                                   'OPENAI_APIKEY': 'keyvalue',
                                   'GITHUB_PAT': 'patvalue',
                                   'MAX_TOKENS': 'maxvalue',
                                   'BYPASS_CACHE': 'bypassvalue',
                                   'NODE_ENV': 'nodevalue',
                               })
        self.assertEqual(final['status'], COMPLETED)
        self.assertEqual(final['last_message'],
                         'a=[REDACTED] b=[REDACTED] c=maxvalue d=bypassvalue e=nodevalue')

    def test_pem_key_ending_newline_keeps_id_line_in_saved_data(self):
        key = ('-----BEGIN PRIVATE KEY-----\n'
               'MIIEvQIBADANBgkqhkiG9w0BAQEFAASC\n'
               '-----END PRIVATE KEY-----\n')
        script = self._write('pem_key.py', '''
import json, os, sys
sys.stdin.readline()
print(json.dumps({'kind': 'message',
                  'text': os.environ['API_KEY'] + '\\nID: S1\\nStatus: done'}), flush=True)
print(json.dumps({'kind': 'completed'}), flush=True)
''')
        final = run_supervisor(self.store, FakeAdapter(), [sys.executable, str(script)],
                               'task', self.root, 'pem-key', poll_interval=0.02,
                               profile_env={'API_KEY': key})
        self.assertEqual(final['status'], COMPLETED)
        self.assertEqual(final['last_message'], '[REDACTED]\nID: S1\nStatus: done')
        events = [e['data']['text'] for e in self.store.read_events()
                  if e['type'] == 'MESSAGE']
        self.assertEqual(events, ['[REDACTED]\nID: S1\nStatus: done'])
        saved = self.store.events_path.read_text(encoding='utf-8')
        self.assertNotIn('BEGIN PRIVATE KEY', saved)
        self.assertNotIn('MIIEvQIBADANBgkqhkiG9w0BAQEFAASC', saved)

    def test_single_pass_redaction_does_not_corrupt_short_secret(self):
        script = self._write('short_secret.py', '''
import json, sys
sys.stdin.readline()
print(json.dumps({'kind': 'message', 'text': 'flag=AAAA'}), flush=True)
print(json.dumps({'kind': 'completed'}), flush=True)
''')
        final = run_supervisor(self.store, FakeAdapter(), [sys.executable, str(script)],
                               'task', self.root, 'short-secret', poll_interval=0.02,
                               profile_env={'API_KEY': 'AAAA'})
        self.assertEqual(final['status'], COMPLETED)
        messages = [e['data']['text'] for e in self.store.read_events()
                    if e['type'] == 'MESSAGE']
        self.assertEqual(messages, ['flag=[REDACTED]'])
        self.assertEqual(final['last_message'], 'flag=[REDACTED]')
        self.assertNotIn('[RED[REDACTED]CTED]',
                         self.store.events_path.read_text(encoding='utf-8'))

    def test_redact_secret_containing_redacted_marker(self):
        secrets = ['[REDACTED]xyz']
        once = _redact('API_KEY="[REDACTED]xyz"', secrets)
        self.assertEqual(once, 'API_KEY="[REDACTED]"')
        self.assertEqual(_redact(once, secrets), once)

    def test_redact_multiple_secrets_is_single_pass_and_idempotent(self):
        secrets = ['xyz', 'A']
        once = _redact('key=A token=xyz [REDACTED]', secrets)
        self.assertEqual(once, 'key=[REDACTED] token=[REDACTED] [REDACTED]')
        self.assertEqual(_redact(once, secrets), once)
        self.assertNotIn('[RED[REDACTED]CTED]', once)

    def test_multiple_secret_values_are_not_corrupted_on_permission_denial(self):
        script = self._write('multi_secret.py', '''
import json, sys
sys.stdin.readline()
print(json.dumps({'kind': 'permission', 'request_id': 'p1',
                  'tool_input': {'command': 'echo xyzw AAAA'}}), flush=True)
''')
        final = run_supervisor(self.store, FakeAdapter(), [sys.executable, str(script)],
                               'task', self.root, 'multi', poll_interval=0.02,
                               profile_env={'API_KEY': 'AAAA', 'AUTH_TOKEN': 'xyzw'})
        self.assertEqual(final['status'], RETRY_WITH_APPROVAL)
        denials = [e for e in self.store.read_events() if e['type'] == 'PERMISSION_DENIED']
        self.assertEqual(len(denials), 1)
        self.assertEqual(denials[0]['data']['request']['tool_input']['command'],
                         'echo [REDACTED] [REDACTED]')
        self.assertNotIn('[RED[REDACTED]CTED]',
                         self.store.events_path.read_text(encoding='utf-8'))

    @patch('liteorche.supervisor.terminate_process_tree')
    def test_orphan_requires_matching_start_time(self, terminate):
        for status in (RUNNING, WAITING_PERMISSION, CRASHED):
            for saved, actual in ((None, None), ('original', None), ('original', 'other'),
                                  ('original', 'original')):
                terminate.reset_mock()
                self.store.write_state(dict(status=status, pid=123, pid_start_time=saved))
                with patch('liteorche.supervisor.process_start_time', return_value=actual), \
                     patch.object(os, 'getpgid', create=True, return_value=123):
                    if status == CRASHED:
                        cancel_worker(self.store)
                    else:
                        self.assertEqual(wait_worker(self.store)['status'], CRASHED)
                if saved and saved == actual:
                    terminate.assert_called_once_with(123)
                else:
                    terminate.assert_not_called()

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
        with acquire_lock(self.store.lock_path), patch.object(os, 'getpgid', create=True,
                return_value=123), patch('liteorche.supervisor.process_start_time',
                return_value='original'), patch(
                'liteorche.supervisor.terminate_process_tree', side_effect=terminate) as kill:
            self.store.write_state(dict(status=RUNNING, pid=123, pid_start_time='original'))
            self.assertEqual(cancel_worker(self.store)['status'], CANCELLED)
            self.assertEqual(cancel_worker(self.store)['status'], CANCELLED)
            kill.assert_called_once_with(123)

    @patch('liteorche.supervisor.terminate_process_tree')
    def test_cancel_live_worker_without_start_time_uses_pgid_fallback(self, terminate):
        with acquire_lock(self.store.lock_path), \
             patch.object(os, 'getpgid', create=True, return_value=123), \
             patch('liteorche.supervisor.process_start_time', return_value=None):
            self.store.write_state(dict(status=RUNNING, pid=123, pid_start_time=None))
            self.assertEqual(cancel_worker(self.store)['status'], CANCELLED)
        terminate.assert_called_once_with(123)

    @patch('liteorche.supervisor.terminate_process_tree')
    def test_cancel_live_worker_fallback_requires_matching_pgid(self, terminate):
        with acquire_lock(self.store.lock_path), \
             patch.object(os, 'getpgid', create=True, return_value=999), \
             patch('liteorche.supervisor.process_start_time', return_value=None):
            self.store.write_state(dict(status=RUNNING, pid=123, pid_start_time=None))
            self.assertEqual(cancel_worker(self.store)['status'], CANCELLED)
        terminate.assert_not_called()

    @patch('liteorche.supervisor.terminate_process_tree')
    def test_crashed_orphan_never_uses_live_pgid_fallback(self, terminate):
        with patch.object(os, 'getpgid', create=True, return_value=123), \
             patch('liteorche.supervisor.process_start_time', return_value=None):
            self.store.write_state(dict(status=CRASHED, pid=123, pid_start_time=None))
            cancel_worker(self.store)
        terminate.assert_not_called()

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


class FailureOutputTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.store = WorkerStore(self.root, 'run-1', 'worker-1')

    def _run(self, code, adapter):
        return run_supervisor(self.store, adapter, [sys.executable, '-c', code], None,
                              str(self.root), 'a1', poll_interval=0.02)

    sandbox_error = ('CodexSandboxService: App runtime provisioning service is unavailable; '
                     'refusing helper fallback')

    def _codex_run(self, stderr_only=False, recovered=False):
        def command(code, text):
            return json.dumps({'type': 'item.completed', 'item': {
                'type': 'command_execution', 'exit_code': code, 'output': text}})

        lines = [] if stderr_only else [command(1, self.sandbox_error)]
        if recovered:
            lines.append(command(0, 'read succeeded'))
        lines.append(json.dumps({'type': 'turn.completed'}))
        stderr = self.sandbox_error + '\nother warning' if stderr_only else ''
        code = f'import sys; print({chr(10).join(lines)!r}); print({stderr!r}, file=sys.stderr)'
        return run_supervisor(self.store, CodexAdapter(), [sys.executable, '-c', code], None,
                              str(self.root), 'a1', poll_interval=0.02, read_only=True)

    def test_codex_service_failure_overrides_zero_exit(self):
        state = self._codex_run()
        self.assertEqual((state['returncode'], state['status']), (0, FAILED))
        for phrase in ('Windows sandbox service', 'file reads failed', 'not loosened',
                       'Repair or update Codex', 'claude/pi', 'agy is best-effort'):
            self.assertIn(phrase, state['error'])

    def test_codex_service_recovery_is_not_failure(self):
        self.assertEqual(self._codex_run(recovered=True)['status'], COMPLETED)

    def test_codex_service_stderr_takes_priority_over_last_warning(self):
        state = self._codex_run(stderr_only=True)
        self.assertEqual(state['status'], FAILED)
        self.assertIn('Windows sandbox service', state['error'])
        self.assertTrue(state['stderr_tail'].endswith('other warning'))

    def test_stderr_is_saved_with_inherited_env_secret_hidden(self):
        secret = 'inherited-secret-value'
        code = ("import os, sys; sys.stderr.write('boom ' + os.environ['API_TOKEN'] "
                "+ chr(10)); sys.exit(1)")
        with patch.dict(os.environ, {'API_TOKEN': secret}):
            state = self._run(code, FakeAdapter())
        self.assertEqual(state['status'], FAILED)
        self.assertEqual(state['error'], 'boom [REDACTED]')
        self.assertEqual(state['stderr_tail'], 'boom [REDACTED]')
        saved = self.store.events_path.read_text(encoding='utf-8')
        self.assertIn('"reason": "stderr"', saved)
        self.assertNotIn(secret, saved + json.dumps(state))

    def test_non_json_stdout_explains_failure_without_stderr(self):
        class Quiet(FakeAdapter):
            def parse_line(self, line):
                return []
        state = self._run("import sys; print('plain failure'); sys.exit(1)", Quiet())
        self.assertEqual(state['error'], 'plain failure')

    @unittest.skipUnless(sys.platform == 'darwin', 'macOS only')
    def test_start_time_falls_back_to_libproc(self):
        expected = process_start_time(os.getpid())
        with patch('liteorche.supervisor.subprocess.run', side_effect=PermissionError):
            self.assertIsNotNone(process_start_time(os.getpid()))
            if expected is not None:
                self.assertEqual(process_start_time(os.getpid()), expected)


if __name__ == '__main__':
    unittest.main()
