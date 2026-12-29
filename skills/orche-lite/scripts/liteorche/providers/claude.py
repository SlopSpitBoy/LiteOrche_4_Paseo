"""Claude CLI stream-json adapter. Prompts travel over stdin, never argv."""

import json
from typing import Optional

from .base import Capabilities, Event, ProviderAdapter


def _usage(record: dict) -> dict:
    models = record.get('model_usage_since_last_result') or {}
    fallback = record.get('usage') or {}
    rows = [row for row in models.values() if isinstance(row, dict)] if isinstance(models, dict) else []
    data = {
        'usage': models or fallback,
        'raw_cumulative': False,
        # The session total must not be booked as a per-turn cost.
        'total_cost_usd': record.get('total_cost_usd'),
    }
    for field, camel, snake in (
        ('input_tokens', 'inputTokens', 'input_tokens'),
        ('output_tokens', 'outputTokens', 'output_tokens'),
        ('cached_tokens', 'cacheReadInputTokens', 'cache_read_input_tokens'),
        ('cache_creation_tokens', 'cacheCreationInputTokens', 'cache_creation_input_tokens'),
        ('cost_usd', 'costUSD', 'cost_usd'),
    ):
        values = [row.get(camel, row.get(snake)) for row in rows]
        if values and all(type(value) in (int, float) for value in values):
            data[field] = sum(values)
        elif isinstance(fallback, dict):
            value = fallback.get(snake, fallback.get(camel))
            if type(value) in (int, float):
                data[field] = value
    return data


class ClaudeAdapter(ProviderAdapter):
    name = 'claude'
    capabilities = Capabilities(
        supports_resume=True, supports_live_permission=True, supports_retry_approval=True,
        supports_pretool_hook=True, supports_usage_stream=True, approval_scope='command',
        supports_steer=True,
    )

    def build_launch_cmd(self, prompt: str, **options) -> list[str]:
        """Write prompt to stdin as plain text, or format_user_message for live approval."""
        cmd = ['claude', '-p', '--output-format', 'stream-json', '--verbose']
        for key in ('model', 'effort', 'permission_mode'):
            if options.get(key):
                cmd.extend(['--' + key.replace('_', '-'), options[key]])
        if options.get('live_permission'):
            cmd.extend(['--input-format', 'stream-json', '--permission-prompts', 'host',
                        '--permission-prompt-tool', 'stdio'])
        return cmd

    def build_resume_cmd(self, session_id: str, prompt: str, **options) -> list[str]:
        return self.build_launch_cmd(prompt, **options) + ['--resume', session_id]

    @staticmethod
    def format_user_message(prompt: str) -> str:
        return json.dumps({'type': 'user', 'message': {'role': 'user', 'content': prompt}})

    def parse_line(self, line: str) -> list[Event]:
        try:
            record = json.loads(line)
        except json.JSONDecodeError:
            return []
        if not isinstance(record, dict):
            return []
        kind = record.get('type')
        if kind == 'system':
            if record.get('subtype') == 'init' and record.get('session_id'):
                return [Event('SESSION_STARTED', {'session_id': record['session_id']})]
            if record.get('subtype') == 'permission_denied':
                return [Event('ERROR', record)]
        if kind == 'assistant':
            message = record.get('message')
            blocks = message.get('content') if isinstance(message, dict) else None
            if not isinstance(blocks, list):
                return []
            events = []
            for block in blocks:
                if not isinstance(block, dict):
                    continue
                if block.get('type') == 'text' and isinstance(block.get('text'), str):
                    events.append(Event('MESSAGE', {'text': block['text']}))
                elif block.get('type') == 'tool_use':
                    events.append(Event('TOOL_CALL', {
                        'tool_name': block.get('name'), 'tool_input': block.get('input', {}),
                        'tool_use_id': block.get('id'),
                    }))
            return events
        if kind == 'control_request':
            request = record.get('request')
            if isinstance(request, dict) and request.get('subtype') == 'can_use_tool':
                return [Event('PERMISSION_REQUEST', {
                    'request_id': record.get('request_id'), 'tool_name': request.get('tool_name'),
                    'tool_input': request.get('input', {}), 'tool_use_id': request.get('tool_use_id'),
                    'approval_scope': self.capabilities.approval_scope,
                })]
        if kind == 'result':
            return [Event('USAGE', _usage(record)), Event('COMPLETED', {
                'result': record.get('result'), 'is_error': record.get('is_error', False),
                'permission_denials': record.get('permission_denials', []),
            })]
        return []

    def format_permission_response(self, req_id, decision: str,
                                   updated_input: Optional[dict] = None) -> str:
        if decision not in ('allow', 'deny'):
            raise ValueError('Expected allow or deny')
        response = {'behavior': decision}
        if decision == 'deny':
            response['message'] = 'Permission denied by user.'
        else:
            response['updatedInput'] = updated_input if updated_input is not None else {}
        return json.dumps({'type': 'control_response', 'response': {
            'subtype': 'success', 'request_id': req_id, 'response': response,
        }})
