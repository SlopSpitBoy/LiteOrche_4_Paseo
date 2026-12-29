import json
from pathlib import Path
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'skills' / 'orche-lite' / 'scripts'))
from liteorche.providers.base import Capabilities
from liteorche.providers.claude import ClaudeAdapter


class ClaudeTests(unittest.TestCase):
    def setUp(self):
        self.adapter = ClaudeAdapter()

    def parse(self, **record):
        return self.adapter.parse_line(json.dumps(record) + '\n')

    def test_capabilities(self):
        self.assertEqual(self.adapter.name, 'claude')
        self.assertEqual(self.adapter.capabilities, Capabilities(
            supports_resume=True, supports_live_permission=True, supports_retry_approval=True,
            supports_pretool_hook=True, supports_usage_stream=True, supports_steer=True, approval_scope='command'))

    def test_commands_and_stdin(self):
        prompt = 'Check & echo %PATH%\n"second line"'
        base = ['claude', '-p', '--output-format', 'stream-json', '--verbose']
        self.assertEqual(self.adapter.build_launch_cmd(prompt), base)
        options = dict(model='sonnet', effort='high', permission_mode='default', live_permission=True)
        expected = base + ['--model', 'sonnet', '--effort', 'high', '--permission-mode', 'default',
                           '--input-format', 'stream-json', '--permission-prompts', 'host',
                           '--permission-prompt-tool', 'stdio']
        self.assertEqual(self.adapter.build_launch_cmd(prompt, **options), expected)
        self.assertEqual(self.adapter.build_resume_cmd('s1', prompt, **options),
                         expected + ['--resume', 's1'])
        line = self.adapter.format_user_message(prompt)
        self.assertEqual(len(line.splitlines()), 1)
        self.assertEqual(json.loads(line), {'type': 'user', 'message': {'role': 'user', 'content': prompt}})

    def test_init_and_assistant(self):
        event, = self.parse(type='system', subtype='init', session_id='s1')
        self.assertEqual(event.type, 'SESSION_STARTED')
        self.assertEqual(event.data['session_id'], 's1')
        events = self.parse(type='assistant', message={'role': 'assistant', 'content': [
            {'type': 'text', 'text': 'Checking'}, {'type': 'thinking', 'thinking': '...'},
            {'type': 'tool_use', 'name': 'Read', 'id': 't1', 'input': {'file_path': 'README.md'}},
        ]})
        self.assertEqual([e.type for e in events], ['MESSAGE', 'TOOL_CALL'])
        self.assertEqual(events[0].data['text'], 'Checking')
        self.assertEqual(events[1].data, {'tool_name': 'Read', 'tool_use_id': 't1',
                                          'tool_input': {'file_path': 'README.md'}})

    def test_approval_and_denial(self):
        tool = {'tool_name': 'Bash', 'tool_use_id': 't1'}
        args = {'command': 'pwd'}
        event, = self.parse(type='control_request', request_id='r1', request={
            'subtype': 'can_use_tool', 'input': args, **tool})
        self.assertEqual(event.type, 'PERMISSION_REQUEST')
        self.assertEqual(event.data, {'request_id': 'r1', 'approval_scope': 'command',
                                      'tool_input': args, **tool})
        denied, = self.parse(type='system', subtype='permission_denied', tool_input=args, **tool)
        self.assertEqual(denied.type, 'ERROR')
        self.assertEqual(denied.data['subtype'], 'permission_denied')
        self.assertEqual(denied.data['tool_input'], args)

    def test_model_deltas_not_session_totals(self):
        models = {'a': {'inputTokens': 5, 'outputTokens': 2, 'costUSD': 0.01},
                  'b': {'inputTokens': 2, 'outputTokens': 1, 'costUSD': 0.02}}
        usage, end = self.parse(type='result', subtype='success', result='done', is_error=False,
                                model_usage_since_last_result=models, total_cost_usd=1.5,
                                modelUsage={'a': {'inputTokens': 300}}, usage={'input_tokens': 10})
        self.assertEqual([usage.type, end.type], ['USAGE', 'COMPLETED'])
        self.assertEqual(usage.data['usage'], models)
        self.assertEqual(usage.data['input_tokens'], 7)
        self.assertEqual(usage.data['output_tokens'], 3)
        self.assertAlmostEqual(usage.data['cost_usd'], 0.03)
        self.assertEqual(usage.data['total_cost_usd'], 1.5)
        self.assertIs(usage.data['raw_cumulative'], False)
        self.assertEqual(end.data, {'result': 'done', 'is_error': False, 'permission_denials': []})

    def test_cache_creation_separate_from_hits(self):
        models = {'a': {'cacheCreationInputTokens': 5}, 'b': {'cache_creation_input_tokens': 7}}
        event, _ = self.parse(type='result', model_usage_since_last_result=models)
        self.assertEqual(event.data['cache_creation_tokens'], 12)
        self.assertIsNone(event.data.get('cached_tokens'))
        for key in ('cacheCreationInputTokens', 'cache_creation_input_tokens'):
            event, _ = self.parse(type='result', usage={key: 0})
            self.assertEqual(event.data['cache_creation_tokens'], 0)

    def test_usage_fallback_and_error(self):
        counts = {'input_tokens': 4, 'output_tokens': 6, 'cache_read_input_tokens': 22}
        denials = [{'tool_name': 'Bash', 'tool_use_id': 't1', 'tool_input': {'command': 'pwd'}}]
        usage, end = self.parse(type='result', usage=counts, total_cost_usd=3, result='failed',
                                is_error=True, permission_denials=denials)
        self.assertEqual(usage.data['usage'], counts)
        self.assertEqual(usage.data['cached_tokens'], 22)
        self.assertNotIn('cost_usd', usage.data)
        self.assertEqual(end.data, {'result': 'failed', 'is_error': True, 'permission_denials': denials})

    def test_permission_response(self):
        for decision in ('allow', 'deny'):
            args = {'command': 'pwd'}
            packet = json.loads(self.adapter.format_permission_response('r1', decision, args))
            self.assertEqual(packet['type'], 'control_response')
            envelope = packet['response']
            self.assertEqual(envelope['subtype'], 'success')
            self.assertEqual(envelope['request_id'], 'r1')
            body = envelope['response']
            self.assertEqual(body['behavior'], decision)
            if decision == 'allow':
                self.assertEqual(body['updatedInput'], args)
            else:
                self.assertTrue(body['message'])
                self.assertNotIn('updatedInput', body)
        with self.assertRaises(ValueError):
            self.adapter.format_permission_response('r1', 'unknown')

    def test_permission_response_defaults_and_req_id_type(self):
        packet = json.loads(self.adapter.format_permission_response(0, 'allow'))
        envelope = packet['response']
        self.assertEqual(envelope['request_id'], 0)
        self.assertIsInstance(envelope['request_id'], int)
        self.assertEqual(envelope['response'], {'behavior': 'allow', 'updatedInput': {}})

    def test_ignored_lines(self):
        for line in ('', '  \n', 'notice', '{', 'null', '[]', '{"type":"assistant"}',
                     '{"type":"control_request","request":{"subtype":"other"}}'):
            with self.subTest(line=line):
                self.assertEqual(self.adapter.parse_line(line), [])
