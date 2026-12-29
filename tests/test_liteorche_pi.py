import json
from pathlib import Path
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'skills' / 'orche-lite' / 'scripts'))
from liteorche.providers.base import Capabilities
from liteorche.providers.pi import PiAdapter


class PiTests(unittest.TestCase):
    def setUp(self):
        self.adapter = PiAdapter()

    def parse(self, **record):
        return self.adapter.parse_line(json.dumps(record) + '\n')

    def test_capabilities(self):
        self.assertEqual(self.adapter.name, 'pi')
        self.assertEqual(self.adapter.capabilities, Capabilities(
            supports_resume=True, supports_usage_stream=True, supports_steer=True))
        self.assertIsNone(self.adapter.format_permission_response('r', 'allow'))

    def test_commands_keep_prompt_on_stdin(self):
        prompt = '--flag & %PATH%\n"다음 줄"\n' * 5000
        base = ['pi', '-p', '--mode', 'json']
        self.assertEqual(self.adapter.build_launch_cmd(prompt), base)
        expected = base + ['--model', 'test-model', '--thinking', 'high']
        self.assertEqual(self.adapter.build_launch_cmd(prompt, model='test-model', effort='high'), expected)
        self.assertEqual(self.adapter.build_resume_cmd('s1', prompt, model='test-model', thinking='high'),
                         expected + ['--session', 's1'])

    def test_read_only_tools(self):
        for mode in ('read-only', 'readonly', 'plan'):
            cmd = self.adapter.build_launch_cmd('task', mode=mode)
            self.assertEqual(cmd[-3:], ['--no-mcp', '--tools', 'read,grep,find,ls'])
            self.assertEqual(self.adapter.build_resume_cmd('s', 'task', mode=mode),
                             cmd + ['--session', 's'])

    def test_session(self):
        event, = self.parse(type='session', id='s1')
        self.assertEqual((event.type, event.data), ('SESSION_STARTED', {'session_id': 's1'}))

    def test_assistant_usage_once(self):
        counts = {'input': 10, 'output': 3, 'cacheRead': 5, 'cacheWrite': 2, 'cost': {'total': 0.01}}
        message = {'role': 'assistant', 'content': [{'type': 'thinking'}, {'type': 'text', 'text': 'Done'}],
                   'usage': counts}
        for kind in ('message_update', 'turn_end'):
            self.assertEqual(self.parse(type=kind, message=message), [])
        text, usage = self.parse(type='message_end', message=message)
        self.assertEqual((text.type, text.data), ('MESSAGE', {'text': 'Done'}))
        self.assertEqual(usage.type, 'USAGE')
        self.assertEqual(usage.data, {'input_tokens': 10, 'output_tokens': 3, 'cached_tokens': 5,
                                      'cache_creation_tokens': 2, 'cost_usd': 0.01,
                                      'raw_cumulative': False, 'usage': counts})
        end, = self.parse(type='agent_end', messages=[message])
        self.assertEqual(end.type, 'COMPLETED')
        self.assertFalse(end.data['is_error'])

    def test_cache_writes_are_not_hits(self):
        for counts in (dict(cacheRead=4, cacheWrite=8), dict(cacheWrite=12)):
            event, = self.parse(type='message_end', message=dict(role='assistant', usage=counts))
            self.assertEqual(event.data['cached_tokens'], 4)
            self.assertEqual(event.data['usage']['cacheWrite'], counts['cacheWrite'])
        self.assertEqual(event.data['cache_creation_tokens'], 20)

    def test_attempt_usage_snapshots(self):
        def usage(n):
            counts = dict(input=n, output=3, cacheRead=2, reasoning=1, cost={'total': 0.125})
            event, = self.parse(type='message_end', message=dict(role='assistant', usage=counts))
            self.assertEqual(event.type, 'USAGE')
            return event.data

        first, last = usage(10), usage(15)
        self.assertEqual(first['input_tokens'], 10)
        self.assertEqual(last['input_tokens'], 25)
        self.assertEqual(last['output_tokens'], 6)
        self.assertEqual(last['cached_tokens'], 4)
        self.assertEqual(last['reasoning_tokens'], 2)
        self.assertEqual(last['cost_usd'], 0.25)
        self.assertFalse(last['raw_cumulative'])
        self.adapter = PiAdapter()
        self.assertEqual(usage(5)['input_tokens'], 5)

    def test_truncated_or_aborted(self):
        for reason in ('length', 'aborted'):
            message = dict(role='assistant', stopReason=reason)
            error, = self.parse(type='message_end', message=message)
            self.assertEqual((error.type, error.data['message']), ('ERROR', reason))
            end, = self.parse(type='agent_end', messages=[message])
            self.assertTrue(end.data['is_error'])

    def test_tool_call(self):
        block = {'type': 'toolCall', 'name': 'read', 'id': 't1', 'arguments': {'path': 'README.md'}}
        tool, = self.parse(type='message_end', message={'role': 'assistant', 'content': [block]})
        self.assertEqual(tool.type, 'TOOL_CALL')
        self.assertEqual(tool.data, {'tool_name': 'read', 'tool_use_id': 't1', 'tool_input': block['arguments']})

    def test_errors(self):
        error, = self.parse(type='error', message='failed')
        self.assertEqual(error.type, 'ERROR')
        message = {'role': 'assistant', 'stopReason': 'error', 'errorMessage': 'failed',
                   'usage': {'output': 0, 'cost': None}}
        usage, error = self.parse(type='message_end', message=message)
        self.assertNotIn('cost_usd', usage.data)
        self.assertEqual((error.type, error.data['message']), ('ERROR', 'failed'))
        end, = self.parse(type='agent_end', messages=[message])
        self.assertTrue(end.data['is_error'])

    def test_ignored_lines(self):
        for line in ('', 'notice', '{', 'null', '[]', '{"type":"session"}', '{"type":"message_end"}'):
            self.assertEqual(self.adapter.parse_line(line), [])
        for role in ('user', 'toolResult'):
            message = {'role': role, 'content': [{'type': 'text', 'text': 'ignored'}]}
            self.assertEqual(self.parse(type='message_end', message=message), [])
