import json
from pathlib import Path
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'skills' / 'orche-lite' / 'scripts'))
from liteorche.providers.base import Capabilities
from liteorche.providers.gemini import GeminiAdapter


class GeminiTests(unittest.TestCase):
    def setUp(self):
        self.adapter = GeminiAdapter()

    def parse(self, **record):
        return self.adapter.parse_line(json.dumps(record) + '\n')

    def test_capabilities(self):
        self.assertEqual(self.adapter.name, 'gemini')
        self.assertEqual(self.adapter.capabilities, Capabilities(
            supports_resume=True, supports_live_permission=False,
            supports_retry_approval=False, supports_pretool_hook=False,
            supports_usage_stream=True, supports_steer=True, approval_scope='none'))

    def test_launch_and_resume(self):
        prompt = 'Check & echo %PATH%\n"second line"'
        base = ['gemini', '-p', '', '--output-format', 'stream-json']
        self.assertEqual(self.adapter.build_launch_cmd(prompt), base)
        self.assertNotIn(prompt, self.adapter.build_resume_cmd('s1', prompt))
        self.assertEqual(self.adapter.build_launch_cmd(prompt, sandbox=True), base + ['--sandbox'])
        cmd = self.adapter.build_launch_cmd(
            prompt, model='test-model', approval_mode='default', sandbox='docker')
        self.assertEqual(cmd, base + ['--model', 'test-model',
                                      '--approval-mode', 'default', '--sandbox'])
        self.assertEqual(self.adapter.build_resume_cmd('s1', prompt, model='test-model'),
                         base + ['--model', 'test-model', '--resume', 's1'])

    def test_untrusted_profile_options_ignored(self):
        prompt = 'prompt'
        base = ['gemini', '-p', '', '--output-format', 'stream-json']
        self.assertEqual(self.adapter.build_launch_cmd(
            prompt, approval_mode='bogus', sandbox='bogus'), base)
        self.assertEqual(self.adapter.build_launch_cmd(prompt, sandbox=False), base)

    def test_init_and_session(self):
        event, = self.parse(type='init', session_id='s1', model='test-model')
        self.assertEqual((event.type, event.data), ('SESSION_STARTED', {'session_id': 's1'}))
        event, = self.parse(type='session', session_id='s2')
        self.assertEqual((event.type, event.data), ('SESSION_STARTED', {'session_id': 's2'}))
        self.assertEqual(self.parse(type='init'), [])

    def test_messages_and_deltas(self):
        event, = self.parse(type='message', role='assistant', content='Hello', delta=False)
        self.assertEqual(event.type, 'MESSAGE')
        self.assertEqual(event.data, {'text': 'Hello', 'delta': False})
        event, = self.parse(type='message', role='assistant', content='Hel', delta=True)
        self.assertEqual(event.data, {'text': 'Hel', 'delta': True})
        event, = self.parse(type='message', role='assistant', content='lo', delta=True)
        self.assertEqual(event.data['text'], 'Hello')
        event, = self.parse(type='assistant', message={'content': 'Done'})
        self.assertEqual(event.data, {'text': 'Done', 'delta': False})
        event, = self.parse(type='delta', text='lo')
        self.assertEqual(event.data, {'text': 'lo', 'delta': True})
        self.assertEqual(self.parse(type='message', role='user', content='hi'), [])

    def test_delta_boundaries(self):
        for boundary in (dict(type='tool_call'), dict(type='tool_use'), dict(type='tool_result'),
                         dict(type='message', role='user', content='next')):
            with self.subTest(boundary=boundary):
                self.parse(type='message', role='assistant', content='Checking...', delta=True)
                self.parse(**boundary)
                self.parse(type='message', role='assistant', content='ID: ', delta=True)
                event, = self.parse(type='message', role='assistant', content='s1', delta=True)
                self.assertEqual(event.data['text'], 'ID: s1')

    def test_tool_call(self):
        event, = self.parse(type='tool_call', tool_name='read_file', tool_id='t1',
                            args={'file_path': 'README.md'})
        self.assertEqual(event.type, 'TOOL_CALL')
        self.assertEqual(event.data, {'tool_name': 'read_file', 'tool_use_id': 't1',
                                      'tool_input': {'file_path': 'README.md'}})

        event, = self.parse(type='tool_use', parameters={'path': 'README.md'})
        self.assertEqual(event.data['tool_input'], {'path': 'README.md'})

    def test_result_usage_and_completion(self):
        stats = {'input_tokens': 12, 'output_tokens': 4, 'cached': 3, 'total_tokens': 16}
        usage, done = self.parse(type='result', status='success', response='done', stats=stats)
        self.assertEqual((usage.type, done.type), ('USAGE', 'COMPLETED'))
        self.assertEqual(usage.data['usage'], stats)
        self.assertEqual(usage.data['input_tokens'], 12)
        self.assertEqual(usage.data['output_tokens'], 4)
        self.assertEqual(usage.data['cached_tokens'], 3)
        self.assertEqual(usage.data['total_tokens'], 16)
        self.assertIs(usage.data['raw_cumulative'], False)
        self.assertEqual(done.data, {'result': 'done', 'is_error': False, 'status': 'success'})

    def test_usage_camel_case_and_stats_event(self):
        usage, = self.parse(type='usage', usage={'inputTokens': 5, 'outputTokens': 2})
        self.assertEqual((usage.data['input_tokens'], usage.data['output_tokens']), (5, 2))
        usage, = self.parse(type='stats', stats={'promptTokenCount': 7,
                                                 'candidatesTokenCount': 3,
                                                 'cachedContentTokenCount': 1})
        self.assertEqual((usage.data['input_tokens'], usage.data['output_tokens'],
                          usage.data['cached_tokens']), (7, 3, 1))

    def test_empty_result_preserves_stats(self):
        events = self.parse(type='stats', stats={'input_tokens': 12})
        events += self.parse(type='result', stats={}, status='success')
        self.assertEqual([e.type for e in events], ['USAGE', 'COMPLETED'])
        self.assertEqual(events[0].data['input_tokens'], 12)
        usage, done = self.parse(type='result', stats={'output_tokens': 0})
        self.assertEqual(usage.data['output_tokens'], 0)

    def test_error_and_permission(self):
        event, = self.parse(type='error', severity='error', message='boom')
        self.assertEqual(event.type, 'ERROR')
        self.assertEqual(event.data['message'], 'boom')
        done, = self.parse(type='result', status='error', error={'message': 'failed'})
        self.assertEqual(done.type, 'COMPLETED')
        self.assertIs(done.data['is_error'], True)
        self.assertIsNone(self.adapter.format_permission_response('r1', 'allow'))

    def test_ignored_lines(self):
        for line in ('', '  \n', 'notice', '{', 'null', '[]', '{"type":"unknown"}',
                     '{"type":"message","role":"assistant"}',
                     '{"type":"session","session_id":""}'):
            with self.subTest(line=line):
                self.assertEqual(self.adapter.parse_line(line), [])


if __name__ == '__main__':
    unittest.main()
