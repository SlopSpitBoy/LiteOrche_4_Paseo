import json
from pathlib import Path
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'skills' / 'orche-lite' / 'scripts'))
from liteorche.providers.base import Capabilities
from liteorche.providers.codex import CodexAdapter


class CodexTests(unittest.TestCase):
    def setUp(self):
        self.adapter = CodexAdapter()
        self.server = CodexAdapter(app_server=True)

    def test_capabilities(self):
        self.assertEqual(self.adapter.name, 'codex')
        for adapter in (self.adapter, self.server):
            self.assertEqual(adapter.capabilities, Capabilities(
                supports_resume=True, supports_live_permission=False,
                supports_retry_approval=True, supports_pretool_hook=False,
                supports_usage_stream=True, supports_steer=True, approval_scope='sandbox'))
        self.assertFalse(self.server.capabilities.supports_live_permission)

    def test_launch(self):
        base = ['codex', 'exec', '--json', '--skip-git-repo-check']
        self.assertEqual(self.adapter.build_launch_cmd('prompt'), base + ['-'])
        cmd = self.adapter.build_launch_cmd('prompt', model='test-model', sandbox='read-only', effort='high')
        self.assertEqual(cmd, base + ['--model', 'test-model', '--sandbox', 'read-only',
                                     '--effort', 'high', '-'])

    def test_launch_effort_aliases(self):
        for key in ('model_reasoning_effort', 'reasoning_effort', 'effort'):
            with self.subTest(key=key):
                cmd = self.adapter.build_launch_cmd('prompt', **{key: 'high'})
                self.assertEqual(cmd[-3:], ['--effort', 'high', '-'])

    def test_resume(self):
        self.assertEqual(self.adapter.build_resume_cmd('thread-1', 'prompt'), [
            'codex', 'exec', 'resume', 'thread-1', '--json', '--skip-git-repo-check', '-'])
        cmd = self.adapter.build_resume_cmd('thread-1', 'prompt', model='test-model',
                                            sandbox='read-only', effort='high')
        self.assertEqual(cmd, [
            'codex', 'exec', 'resume', 'thread-1', '--json', '--skip-git-repo-check',
            '--model', 'test-model', '--effort', 'high',
            '-c', 'sandbox_mode=read-only', '-'])

    def test_resume_effort_aliases(self):
        for key in ('model_reasoning_effort', 'reasoning_effort', 'effort'):
            with self.subTest(key=key):
                cmd = self.adapter.build_resume_cmd('thread-1', 'prompt', **{key: 'high'})
                self.assertEqual(cmd[-3:], ['--effort', 'high', '-'])

    def test_thread_and_message(self):
        event, = self.adapter.parse_line('{"type":"thread.started","thread_id":"t"}')
        self.assertEqual((event.type, event.data), ('SESSION_STARTED', {'session_id': 't'}))
        item = {'type': 'agent_message', 'text': 'Ready', 'phase': 'final_answer'}
        event, = self.adapter.parse_line(json.dumps({'type': 'item.completed', 'item': item}))
        self.assertEqual(event.type, 'MESSAGE')
        self.assertEqual(event.data, {'text': 'Ready', 'phase': 'final_answer'})

    def command_events(self, output, code):
        item = {'type': 'command_execution', 'command': 'example', 'exit_code': code,
                'aggregated_output': output, 'status': 'failed' if code else 'completed'}
        return self.adapter.parse_line(json.dumps({'type': 'item.completed', 'item': item}))

    def test_service_outage_is_not_an_approval_request(self):
        output = ('Command denied by sandbox: CodexSandboxService: APP RUNTIME '
                  'PROVISIONING SERVICE IS UNAVAILABLE; REFUSING HELPER FALLBACK')
        tool, error = self.command_events(output, 1)
        self.assertEqual((tool.type, error.type), ('TOOL_CALL', 'ERROR'))
        self.assertEqual(error.data['reason'], 'codex_sandbox_unavailable')
        self.assertEqual([e.type for e in self.command_events(output, 0)], ['TOOL_CALL'])

    def test_sandbox_denial(self):
        for marker in ('Command denied by sandbox', 'Rejected("approval request failed")'):
            with self.subTest(marker=marker):
                tool, request = self.command_events('Error: ' + marker, 1)
                self.assertEqual(tool.type, 'TOOL_CALL')
                self.assertEqual(tool.data['command'], 'example')
                self.assertEqual(request.type, 'PERMISSION_REQUEST')
                self.assertEqual(request.data['approval_scope'], 'sandbox')
                self.assertIs(request.data['sandbox_denial'], True)

    def test_no_false_denials(self):
        for output, code in [('Not found', 1), ('Command denied by sandbox', 0)]:
            event, = self.command_events(output, code)
            self.assertEqual(event.type, 'TOOL_CALL')

    def test_cumulative_usage(self):
        usage = {'input_tokens': 50, 'output_tokens': 12, 'cached_input_tokens': 20,
                 'reasoning_output_tokens': 4}
        line = json.dumps({'type': 'turn.completed', 'usage': usage})
        event, done = self.adapter.parse_line(line)
        self.assertEqual((event.type, done.type), ('USAGE', 'COMPLETED'))
        self.assertEqual(event.data, {'input_tokens': 50, 'output_tokens': 12,
                                      'cached_tokens': 20, 'reasoning_tokens': 4,
                                      'raw_cumulative': True})

    def test_approval_requests(self):
        for method in ('execCommandApproval', 'applyPatchApproval',
                       'CommandExecutionRequestApproval', 'FileChangeRequestApproval',
                       'item/commandExecution/requestApproval', 'item/fileChange/requestApproval'):
            with self.subTest(method=method):
                rpc = {'jsonrpc': '2.0', 'method': method, 'id': 0, 'params': {'reason': 'test'}}
                event, = self.server.parse_line(json.dumps(rpc))
                self.assertEqual(event.type, 'PERMISSION_REQUEST')
                self.assertEqual(event.data, {'request_id': 0, 'method': method,
                                              'params': rpc['params'], 'approval_scope': 'sandbox'})

    def test_approval_responses(self):
        for decision, expected in [('allow', 'accept'), ('allow_session', 'acceptForSession'),
                                   ('acceptForSession', 'acceptForSession'), ('deny', 'decline'),
                                   ('cancel', 'cancel')]:
            with self.subTest(decision=decision):
                result = self.server.format_permission_response('r', decision)
                self.assertEqual(json.loads(result), {'jsonrpc': '2.0', 'id': 'r',
                                                      'result': {'decision': expected}})
        result = self.server.format_permission_response(0, 'allow')
        payload = json.loads(result)
        self.assertEqual(payload['id'], 0)
        self.assertIsInstance(payload['id'], int)
        self.assertIsNone(self.server.format_permission_response('r', 'unknown'))

    def test_ignored_lines(self):
        for line in ('not json', 'null', '{"type":"turn.started"}', '{"method":"applyPatchApproval"}'):
            self.assertEqual(self.adapter.parse_line(line), [])
