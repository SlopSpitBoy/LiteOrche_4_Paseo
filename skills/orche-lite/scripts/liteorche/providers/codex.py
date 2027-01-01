"""Codex exec stream parsing and app-server approval messages."""

import json
from typing import Optional

from .base import Capabilities, Event, ProviderAdapter


_APPROVAL_METHODS = (
    'execCommandApproval', 'applyPatchApproval',
    'CommandExecutionRequestApproval', 'FileChangeRequestApproval',
    'item/commandExecution/requestApproval', 'item/fileChange/requestApproval',
)
_DENIALS = ('Command denied by sandbox', 'Rejected("approval request failed")')


def sandbox_service_unavailable(text):
    return (isinstance(text, str) and
            'app runtime provisioning service is unavailable; refusing helper fallback' in text.lower())


def command_succeeded(item):
    if item.get('type') != 'command_execution' or item.get('status') in ('failed', 'declined'):
        return False
    code = item.get('exit_code')
    return code == 0 or (code is None and item.get('status') == 'completed')


class CodexAdapter(ProviderAdapter):
    name = 'codex'

    def __init__(self, app_server: bool = False):
        # Live app-server permission handling is not implemented yet; keep it off
        # so exec runs never wait indefinitely for a permission response.
        self._capabilities = Capabilities(
            supports_resume=True, supports_live_permission=False,
            supports_retry_approval=True, supports_pretool_hook=False,
            supports_usage_stream=True, approval_scope='sandbox',
            supports_steer=True,
        )

    @property
    def capabilities(self) -> Capabilities:
        return self._capabilities

    def build_launch_cmd(self, prompt: str, **options) -> list[str]:
        cmd = ['codex', 'exec', '--json', '--skip-git-repo-check']
        for key in ('model', 'sandbox'):
            if options.get(key):
                cmd.extend(['--' + key, options[key]])
        effort = options.get('model_reasoning_effort') or options.get('reasoning_effort') or options.get('effort')
        if effort:
            cmd.extend(['--effort', effort])
        return cmd + ['-']

    def build_resume_cmd(self, session_id: str, prompt: str, **options) -> list[str]:
        cmd = ['codex', 'exec', 'resume', session_id, '--json', '--skip-git-repo-check']
        if options.get('model'):
            cmd.extend(['--model', options['model']])
        effort = options.get('model_reasoning_effort') or options.get('reasoning_effort') or options.get('effort')
        if effort:
            cmd.extend(['--effort', effort])
        if options.get('sandbox'):
            # `codex exec resume` has no --sandbox/-s flag; fall back to the
            # deprecated -c config override so the sandbox mode still applies.
            cmd.extend(['-c', f'sandbox_mode={options["sandbox"]}'])
        return cmd + ['-']

    def parse_line(self, line: str) -> list[Event]:
        try:
            record = json.loads(line)
        except json.JSONDecodeError:
            return []
        if not isinstance(record, dict):
            return []
        if record.get('method') in _APPROVAL_METHODS and record.get('id') is not None:
            return [Event('PERMISSION_REQUEST', {
                'request_id': record['id'], 'method': record['method'],
                'params': record.get('params', {}), 'approval_scope': 'sandbox',
            })]
        kind = record.get('type')
        if kind == 'thread.started' and record.get('thread_id'):
            return [Event('SESSION_STARTED', {'session_id': record['thread_id']})]
        if kind == 'item.completed' and isinstance(record.get('item'), dict):
            item = record['item']
            if item.get('type') == 'agent_message':
                return [Event('MESSAGE', {'text': item.get('text', ''), 'phase': item.get('phase')})]
            if item.get('type') == 'command_execution':
                events = [Event('TOOL_CALL', item)]
                output = item.get('aggregated_output') or item.get('output') or ''
                failed = item.get('status') in ('failed', 'declined') or item.get('exit_code') not in (None, 0)
                if failed and sandbox_service_unavailable(output):
                    events.append(Event('ERROR', {'reason': 'codex_sandbox_unavailable',
                                                  'message': 'Codex Windows sandbox service is unavailable.'}))
                elif failed and isinstance(output, str) and any(marker in output for marker in _DENIALS):
                    events.append(Event('PERMISSION_REQUEST', {
                        'approval_scope': 'sandbox', 'sandbox_denial': True,
                        'command': item.get('command'), 'request_id': item.get('id'),
                    }))
                return events
        if kind == 'turn.completed':
            usage = record.get('usage')
            if not isinstance(usage, dict):
                return [Event('COMPLETED')]
            return [Event('USAGE', {
                'input_tokens': usage.get('input_tokens', 0),
                'output_tokens': usage.get('output_tokens', 0),
                'cached_tokens': usage.get('cached_input_tokens', 0),
                'reasoning_tokens': usage.get('reasoning_output_tokens', 0),
                'raw_cumulative': True,
            }), Event('COMPLETED')]
        return []

    def format_permission_response(self, req_id, decision: str,
                                   updated_input: Optional[dict] = None) -> Optional[str]:
        value = {'allow': 'accept', 'deny': 'decline', 'allow_session': 'acceptForSession'}.get(decision, decision)
        if value not in ('accept', 'acceptForSession', 'decline', 'cancel'):
            return None
        return json.dumps({'jsonrpc': '2.0', 'id': req_id, 'result': {'decision': value}})
