import json
import os
from pathlib import Path
import sys
import tempfile
import textwrap
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'skills' / 'orche' / 'scripts'))
from liteorche.orchestration import extract_reply
from liteorche.profiles import ProfileError
from liteorche.providers.agy import AgyAdapter
from liteorche.providers.base import Capabilities
from liteorche.runtime import (COMPLETED, FAILED, WorkerStore, prepare_launch,
                               runtime_root)
from liteorche.supervisor import run_supervisor


class AgyAdapterTests(unittest.TestCase):
    def setUp(self):
        self.adapter = AgyAdapter()

    def parse(self, kind, **payload):
        line = json.dumps({'event': kind, kind: payload})
        return self.adapter.parse_line(line + '\n')

    def test_capabilities(self):
        self.assertEqual(self.adapter.name, 'agy')
        self.assertEqual(self.adapter.capabilities, Capabilities(
            supports_resume=True, supports_live_permission=False,
            supports_retry_approval=False, supports_pretool_hook=False,
            supports_usage_stream=True, approval_scope='none'))
        self.assertFalse(self.adapter.prompt_via_stdin)
        self.assertTrue(self.adapter.result_overrides_message)
        self.assertTrue(self.adapter.requires_completion_event)

    def test_launch_model_thinking_and_resume(self):
        prompt = 'Check & echo %PATH%\n"second line"'
        base = ['agy', '--output-format', 'stream-json', '--print', prompt]
        self.assertEqual(self.adapter.build_launch_cmd(prompt), base)
        expected = ['agy', '--model', 'gemini-4-neon-medium',
                    '--output-format', 'stream-json', '--print', prompt]
        self.assertEqual(self.adapter.build_launch_cmd(
            prompt, model='gemini-4-neon', effort='medium'), expected)
        self.assertEqual(self.adapter.build_launch_cmd(
            prompt, model='gemini-4-neon-medium'), expected)
        self.assertEqual(self.adapter.build_launch_cmd(
            prompt, model='gemini-4-neon-medium', effort='medium'), expected)
        self.assertEqual(self.adapter.build_launch_cmd(
            prompt, model='gemini-4-neon-medium', thinking='medium'), expected)
        self.assertEqual(self.adapter.build_resume_cmd('c1', prompt, model='gemini-4-neon',
                                                       effort='medium'),
                         expected + ['--conversation', 'c1'])
        self.assertEqual(self.adapter.build_launch_cmd(
            prompt, model='gemini-4-neon', thinking='high'),
            ['agy', '--model', 'gemini-4-neon-high', '--output-format',
             'stream-json', '--print', prompt])
        self.assertEqual(self.adapter.build_launch_cmd(prompt, effort='high'),
                         ['agy', '--effort', 'high', '--output-format',
                          'stream-json', '--print', prompt])

    def test_conflicting_or_invalid_thinking_rejected(self):
        with self.assertRaisesRegex(ValueError, 'Conflicting agy model/thinking'):
            self.adapter.build_launch_cmd('task', model='gemini-4-neon-medium', effort='high')
        with self.assertRaisesRegex(ValueError, 'Unsupported agy thinking level'):
            self.adapter.build_launch_cmd('task', model='gemini-4-neon', effort='turbo')

    def test_modes_and_no_dangerous_flag(self):
        prompt = 'long ' * 5000
        self.assertIn('--mode', self.adapter.build_launch_cmd(prompt, mode='accept-edits'))
        self.assertEqual(self.adapter.build_launch_cmd(prompt, mode='plan')[-4:-2],
                         ['--mode', 'plan'])
        for mode in ('read-only', 'readonly', 'plan'):
            cmd = self.adapter.build_launch_cmd(prompt, mode=mode)
            self.assertEqual(cmd[-4:-2], ['--mode', 'plan'])
        for cmd in (self.adapter.build_launch_cmd(prompt),
                    self.adapter.build_launch_cmd(prompt, mode='accept-edits')):
            self.assertNotIn('--dangerously-skip-permissions', cmd)
            self.assertEqual(cmd.count(prompt), 1)
            self.assertEqual(cmd[-2:], ['--print', prompt])

    def test_init_and_deltas(self):
        line = json.dumps({'event': 'init', 'conversation_id': 'conv-1',
                           'init': {'model': 'm', 'cwd': '/tmp', 'tools': []}})
        event, = self.adapter.parse_line(line + '\n')
        self.assertEqual((event.type, event.data), ('SESSION_STARTED', {'session_id': 'conv-1'}))
        event, = self.parse('step_update', text_delta='Hel')
        self.assertEqual((event.type, event.data), ('MESSAGE', {'text': 'Hel', 'delta': True}))
        event, = self.parse('step_update', text_delta='lo')
        self.assertEqual(event.data['text'], 'Hello')
        events = self.parse('step_update', tool_name='run_command')
        self.assertEqual(events[0].type, 'TOOL_CALL')
        self.assertEqual(events[0].data['tool_name'], 'run_command')
        event, = self.parse('step_update', text_delta='done')
        self.assertEqual(event.data['text'], 'done')

    def test_usage_not_double_counted(self):
        usage = {'input_tokens': 10, 'output_tokens': 4, 'cached_tokens': 2}
        self.assertEqual([e.type for e in self.parse(
            'step_update', text_delta='x', usage=usage)], ['MESSAGE'])
        # step_update emitted no USAGE; result carries the final counters once.
        events = self.parse('result', status='SUCCESS', response='done', usage=usage)
        self.assertEqual([e.type for e in events], ['USAGE', 'COMPLETED'])
        self.assertEqual(events[0].data['input_tokens'], 10)
        self.assertEqual(events[0].data['output_tokens'], 4)
        self.assertEqual(events[0].data['cached_tokens'], 2)
        self.assertIs(events[0].data['raw_cumulative'], False)
        # If result omits usage, the last step_update snapshot is used, never summed.
        self.adapter = AgyAdapter()
        self.parse('step_update', usage=usage)
        events = self.parse('result', status='SUCCESS', response='done')
        self.assertEqual(events[0].type, 'USAGE')
        self.assertEqual(events[0].data['input_tokens'], 10)

    def test_denied_empty_and_error_are_failures(self):
        denied = [{'tool': 'run_command', 'command': 'rm -rf build'}]
        events = self.parse('result', status='SUCCESS', response='',
                            denied_actions=denied)
        self.assertEqual([e.type for e in events], ['ERROR', 'COMPLETED'])
        self.assertIn('permission denied', events[0].data['message'].lower())
        self.assertIn('run_command', events[0].data['message'])
        self.assertTrue(events[1].data['is_error'])
        self.assertNotIn('permission_denials', events[1].data)
        events = self.parse('result', status='SUCCESS', response='partial',
                            denied_actions=denied)
        self.assertTrue(events[1].data['is_error'])
        events = self.parse('result', status='SUCCESS', response='   ')
        self.assertEqual([e.type for e in events], ['ERROR', 'COMPLETED'])
        self.assertTrue(events[1].data['is_error'])
        self.assertIn('empty response', events[0].data['message'])
        events = self.parse('result', status='ERROR', response='', error={'message': 'boom'})
        self.assertTrue(events[1].data['is_error'])
        self.assertIn('boom', events[0].data['message'])
        events = self.parse('result', status='SUCCESS', response='ok')
        self.assertEqual([e.type for e in events], ['COMPLETED'])
        self.assertFalse(events[0].data['is_error'])
        self.assertEqual(events[0].data['result'], 'ok')
        events = self.adapter.parse_line(json.dumps({
            'event': 'result', 'status': 'SUCCESS', 'response': 'top-level only'}) + '\n')
        self.assertEqual([e.type for e in events], ['ERROR', 'COMPLETED'])
        self.assertTrue(events[1].data['is_error'])
        self.assertIn('nested result', events[0].data['message'])

    def test_ignored_lines(self):
        for line in ('', 'notice', '{', 'null', '[]', '{"event":"unknown"}',
                     '{"event":"init"}', '{"event":"step_update"}',
                     '{"event":"result","result":{"status":"SUCCESS"}'):
            with self.subTest(line=line):
                self.assertEqual(self.adapter.parse_line(line), [])


class AgyRuntimeTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.store = WorkerStore(self.root, 'run-1', 'worker-1')

    def profile(self, **extra):
        profile = dict(provider='agy', executable=sys.executable, args=[], model=None)
        profile.update(extra)
        return profile

    def test_implementation_launch_and_safe_args(self):
        with patch('liteorche.runtime.resolve_safe_executable', return_value=sys.executable):
            spec = dict(provider='agy/gemini-4-neon', cwd=str(self.root), thinking='medium')
            data = prepare_launch(self.store, 'a', 'task', spec,
                                  profile=self.profile(args=['--disable-slash-commands',
                                                             '--print-timeout=30']))
            self.assertEqual(data['adapter'], 'liteorche.providers.agy:AgyAdapter')
            self.assertFalse(data['live_permission'])
            self.assertEqual(data['spec']['read_only'], False)
            self.assertEqual(data['cmd'][data['cmd'].index('--mode') + 1], 'accept-edits')
            self.assertEqual(data['cmd'][data['cmd'].index('--model') + 1],
                             'gemini-4-neon-medium')
            self.assertNotIn('--dangerously-skip-permissions', data['cmd'])
            self.assertEqual(data['cmd'][-2:], ['--disable-slash-commands',
                                                '--print-timeout=30'])
            resumed = prepare_launch(self.store, 'b', 'more', spec, session='conv-1',
                                     profile=self.profile())
            self.assertEqual(resumed['cmd'][-2:], ['--conversation', 'conv-1'])
            for safe in (['-no-server'], ['-print-timeout=30'], ['--model', 'gemini-4-neon']):
                with self.subTest(safe=safe):
                    data = prepare_launch(self.store, 'c', 'task', spec,
                                          profile=self.profile(args=safe))
                    for arg in safe:
                        self.assertIn(arg, data['cmd'])

    def test_read_only_sessions_use_plan_mode(self):
        with patch('liteorche.runtime.resolve_safe_executable', return_value=sys.executable):
            spec = dict(provider='agy/gemini-4-neon', cwd=str(self.root), read_only=True)
            data = prepare_launch(self.store, 'a', 'task', spec,
                                  profile=self.profile(mode='accept-edits'))
            index = data['cmd'].index('--mode')
            self.assertEqual(data['cmd'][index + 1], 'plan')
            self.assertEqual(data['cmd'].count('--mode'), 1)
            for args in (['--mode', 'accept-edits'], ['-mode=auto'],
                         ['--dangerously-skip-permissions']):
                with self.subTest(args=args), self.assertRaises(ProfileError):
                    prepare_launch(self.store, 'a', 'task', spec,
                                   profile=self.profile(args=args, allow_dangerous=True))

    def test_shell_commands_are_discouraged(self):
        with patch('liteorche.runtime.resolve_safe_executable', return_value=sys.executable):
            spec = dict(provider='agy', cwd=str(self.root))
            cases = ((dict(spec, read_only=True), None, {}, True),
                     (spec, None, {}, True),
                     (spec, 'previous', {}, True),
                     (spec, None, dict(mode='auto', allow_dangerous=True), False))
            for case, session, extra, expected in cases:
                with self.subTest(session=session, extra=extra, spec=case):
                    cmd = prepare_launch(self.store, 'a', 'task', case, session,
                                         profile=self.profile(**extra))['cmd']
                    prompt = cmd[cmd.index('--print') + 1]
                    self.assertEqual('Do not run any shell' in prompt, expected)
                    self.assertTrue(prompt.endswith('task'))

    def test_unsafe_args_and_dangerous_modes_rejected(self):
        with patch('liteorche.runtime.resolve_safe_executable', return_value=sys.executable):
            spec = dict(provider='agy', cwd=str(self.root), thinking='high')
            with self.assertRaisesRegex(ProfileError, 'Conflicting agy model/thinking'):
                prepare_launch(self.store, 'a', 'task', spec,
                               profile=self.profile(model='gemini-4-neon-medium'))
            for args in (['--mode', 'auto'], ['--mode=auto'], ['-mode=auto'],
                         ['-mode', 'auto'], ['--dangerously-skip-permissions'],
                         ['-dangerously-skip-permissions'],
                         ['--dangerously-skip-permissions=true'],
                         ['-dangerously-skip-permissions=true']):
                with self.subTest(args=args), self.assertRaisesRegex(
                        ProfileError, 'Dangerous permission mode'):
                    prepare_launch(self.store, 'a', 'task', spec,
                                   profile=self.profile(args=args))
            for args in (['--settings', '{}'], ['--settings={}'], ['-settings={}'],
                         ['-p'], ['--print'], ['-c'], ['--continue'],
                         ['--add-dir', '/tmp'], ['-add-dir=/tmp'], ['--'],
                         ['-'], ['positional'], ['---mode=auto'], ['--mode'],
                         ['--model'], ['--model', '-mode=auto']):
                with self.subTest(args=args), self.assertRaisesRegex(
                        ProfileError, 'Unsafe profile argument'):
                    prepare_launch(self.store, 'a', 'task', spec,
                                   profile=self.profile(args=args))
            with self.assertRaisesRegex(ProfileError, 'Dangerous permission mode'):
                prepare_launch(self.store, 'a', 'task', spec,
                               profile=self.profile(mode='auto'))
            data = prepare_launch(self.store, 'a', 'task', spec,
                                  profile=self.profile(mode='auto', allow_dangerous=True))
            self.assertEqual(data['cmd'][data['cmd'].index('--mode') + 1], 'auto')
            for args in (['--dangerously-skip-permissions'], ['-dangerously-skip-permissions'],
                         ['--mode=auto'], ['-mode', 'auto']):
                with self.subTest(args=args):
                    data = prepare_launch(self.store, 'a', 'task', spec,
                                          profile=self.profile(args=args,
                                                               allow_dangerous=True))
                    self.assertIn(args[0], data['cmd'])

    def test_extract_reply_result_priority_is_agy_only(self):
        env = {'LITEORCHE_HOME': str(self.root)}
        cases = (('worker-claude', 'claude', 'MESSAGE'), ('worker-legacy', None, 'MESSAGE'),
                 ('worker-agy', 'agy', 'RESULT'))
        for worker, provider, expected in cases:
            with self.subTest(provider=provider):
                store = WorkerStore(self.root, 'run-reply', worker)
                state = {'status': COMPLETED, 'attempt_id': 'a',
                         'started_at': '2020-01-01T00:00:00Z', 'last_message': 'MESSAGE'}
                if provider:
                    state['provider'] = provider
                store.write_state(state)
                store.append_event({'type': 'COMPLETED', 'data': {'result': 'RESULT'},
                                    'ts': '2020-01-01T00:00:01Z'})
                self.assertEqual(extract_reply(worker, env=env), expected)

    def test_inline_spec_resolves_agy(self):
        with patch('liteorche.runtime.resolve_safe_executable', return_value=sys.executable):
            with patch.dict(os.environ, LITEORCHE_HOME=str(self.root)):
                data = prepare_launch(self.store, 'a', 'task',
                                      dict(provider='agy/gemini-4-neon', cwd=str(self.root)))
            self.assertEqual(data['provider_name'], 'agy')
            self.assertEqual(data['model'], 'gemini-4-neon')


class AgySupervisorTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.store = WorkerStore(self.root, 'run-agy', 'worker-agy')
        self.script = self.root / 'fake_agy.py'
        self.script.write_text(textwrap.dedent('''
            import json, os, sys
            args = sys.argv[1:]
            mode = os.environ.get('FAKE_AGY_MODE', 'ok')
            secret = os.environ.get('AGY_TEST_TOKEN', '')
            stdin_text = ''
            if mode == 'stdin':
                try:
                    stdin_text = sys.stdin.read() if sys.stdin is not None else ''
                except Exception:
                    stdin_text = 'ERROR'
            def emit(obj):
                sys.stdout.write(json.dumps(obj) + '\\n')
                sys.stdout.flush()
            emit({'event': 'init', 'conversation_id': 'conv-99',
                  'init': {'model': 'gemini-4-neon-medium', 'cwd': os.getcwd(),
                           'tools': []}})
            if mode == 'ok':
                emit({'event': 'step_update', 'step_update': {
                    'conversation_id': 'conv-99', 'step_index': 1, 'state': 'DONE',
                    'step_type': 'agent_response',
                    'text_delta': 'intermediate only ' + secret,
                    'usage': {'input_tokens': 10, 'output_tokens': 4,
                              'thinking_tokens': 0, 'cache_read_tokens': 0,
                              'total_tokens': 14}}})
                emit({'event': 'result', 'result': {
                    'conversation_id': 'conv-99', 'status': 'SUCCESS',
                    'response': 'ID: s1 ' + secret + ' Status: done',
                    'num_turns': 1,
                    'usage': {'input_tokens': 10, 'output_tokens': 4,
                              'thinking_tokens': 0, 'cache_read_tokens': 0,
                              'total_tokens': 14},
                    'denied_actions': []}})
            elif mode == 'delta':
                emit({'event': 'step_update', 'step_update': {
                    'step_type': 'agent_response', 'state': 'DONE',
                    'text_delta': 'WRONG INTERMEDIATE'}})
                emit({'event': 'result', 'result': {
                    'status': 'SUCCESS', 'response': 'FINAL RESPONSE',
                    'denied_actions': []}})
            elif mode == 'stdin':
                emit({'event': 'result', 'result': {
                    'status': 'SUCCESS',
                    'response': 'stdin-empty=%s argv-task=%s' % (
                        stdin_text == '', 'task' in args),
                    'denied_actions': []}})
            elif mode == 'denied':
                emit({'event': 'result', 'result': {
                    'status': 'SUCCESS', 'response': '',
                    'usage': {'input_tokens': 3, 'output_tokens': 1},
                    'denied_actions': [{'tool': 'run_command', 'command': 'touch x'}]}})
            elif mode == 'missing':
                emit({'event': 'step_update', 'step_update': {
                    'step_type': 'agent_response', 'state': 'DONE',
                    'text_delta': 'ID: s1 Status: done'}})
            elif mode == 'badjson':
                sys.stdout.write('{"event": "result", "result": {"status": "SUCCESS", "response": "ok"\\n')
                sys.stdout.flush()
            elif mode == 'toplevel':
                emit({'event': 'result', 'status': 'SUCCESS', 'response': 'top-level only'})
            else:
                emit({'event': 'result', 'result': {
                    'status': 'SUCCESS', 'response': '',
                    'usage': {'input_tokens': 3, 'output_tokens': 1}}})
        '''), encoding='utf-8')

    def run_fake(self, mode, secret='test-secret-value'):
        cmd = [sys.executable, str(self.script), '--model', 'gemini-4-neon-medium',
               '--output-format', 'stream-json', '--print', 'task']
        with patch.dict(os.environ, FAKE_AGY_MODE=mode):
            return run_supervisor(
                self.store, AgyAdapter(), cmd, 'task', str(self.root), 'attempt-1',
                usage_root=self.root, provider_name='agy', model='gemini-4-neon-medium',
                poll_interval=0.02, read_only=False,
                profile_env={'AGY_TEST_TOKEN': secret})

    def test_fake_cli_success_resume_usage_and_redaction(self):
        secret = 'test-secret-value'
        final = self.run_fake('ok', secret)
        self.assertEqual(final['status'], COMPLETED)
        self.assertEqual(final['session_id'], 'conv-99')
        self.assertEqual(final['last_message'], 'ID: s1 [REDACTED] Status: done')
        self.assertEqual(final['usage']['input_tokens'], 10)
        self.assertEqual(final['usage']['output_tokens'], 4)
        ledger = json.loads((self.root / 'usage' / 'run-agy-worker-agy-attempt-1.json')
                            .read_text(encoding='utf-8'))
        self.assertEqual(ledger['input_tokens'], 10)
        self.assertEqual(ledger['output_tokens'], 4)
        self.assertEqual(ledger['provider'], 'agy')
        for path in self.root.rglob('*'):
            if path.is_file():
                self.assertNotIn(secret.encode(), path.read_bytes(), str(path))
        events = self.store.read_events()
        usage_events = [e for e in events if e['type'] == 'USAGE']
        self.assertEqual(len(usage_events), 1)

    def test_fake_cli_final_result_beats_deltas(self):
        final = self.run_fake('delta')
        self.assertEqual(final['status'], COMPLETED)
        self.assertEqual(final['last_message'], 'FINAL RESPONSE')
        messages = [e['data']['text'] for e in self.store.read_events()
                    if e['type'] == 'MESSAGE']
        self.assertEqual(messages, ['WRONG INTERMEDIATE'])
        state = self.store.read_state()
        state['last_message'] = 'WRONG INTERMEDIATE'
        self.store.write_state(state)
        self.assertEqual(extract_reply('worker-agy', env={'LITEORCHE_HOME': str(self.root)}),
                         'FINAL RESPONSE')

    def test_fake_cli_never_sends_prompt_to_stdin(self):
        final = self.run_fake('stdin')
        self.assertEqual(final['status'], COMPLETED)
        self.assertEqual(final['last_message'], 'stdin-empty=True argv-task=True')

    def test_fake_cli_denial_and_empty_response_fail(self):
        final = self.run_fake('denied')
        self.assertEqual(final['status'], FAILED)
        messages = [e['data'].get('message', '') for e in self.store.read_events()
                    if e['type'] == 'ERROR']
        self.assertTrue(any('permission denied' in m.lower() and 'run_command' in m
                            for m in messages), messages)
        self.store = WorkerStore(self.root, 'run-agy', 'worker-empty')
        final = self.run_fake('empty')
        self.assertEqual(final['status'], FAILED)

    def test_fake_cli_missing_or_malformed_result_fails_with_rc0(self):
        for mode in ('missing', 'badjson', 'toplevel'):
            with self.subTest(mode=mode):
                self.store = WorkerStore(self.root, 'run-agy', 'worker-' + mode)
                final = self.run_fake(mode)
                self.assertEqual(final['status'], FAILED)
                self.assertEqual(final['returncode'], 0)
                reasons = [e['data'].get('reason') for e in self.store.read_events()
                           if e['type'] == 'ERROR']
                if mode == 'toplevel':
                    self.assertIn('invalid_result', reasons)
                else:
                    self.assertIn('missing_result', reasons)


if __name__ == '__main__':
    unittest.main()
