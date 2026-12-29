"""Pi print-mode JSON adapter. Send the plain prompt through stdin and close it."""

import json
from typing import Optional

from .base import Capabilities, Event, ProviderAdapter


class PiAdapter(ProviderAdapter):
    name = 'pi'
    capabilities = Capabilities(supports_resume=True, supports_usage_stream=True,
                                supports_steer=True)

    def __init__(self):
        self._totals = {}

    def build_launch_cmd(self, prompt: str, **options) -> list[str]:
        cmd = ['pi', '-p', '--mode', 'json']
        if options.get('mode') in ('read-only', 'readonly', 'read_only', 'plan'):
            cmd.extend(['--no-mcp', '--tools', 'read,grep,find,ls'])
        if options.get('model'):
            cmd.extend(['--model', options['model']])
        thinking = options.get('thinking') or options.get('effort')
        if thinking:
            cmd.extend(['--thinking', thinking])
        return cmd

    def build_resume_cmd(self, session_id: str, prompt: str, **options) -> list[str]:
        return self.build_launch_cmd(prompt, **options) + ['--session', session_id]

    def parse_line(self, line: str) -> list[Event]:
        try:
            record = json.loads(line)
        except json.JSONDecodeError:
            return []
        if not isinstance(record, dict):
            return []
        kind = record.get('type')
        if kind == 'session' and record.get('id'):
            return [Event('SESSION_STARTED', {'session_id': record['id']})]
        if kind == 'error':
            return [Event('ERROR', record)]
        if kind == 'agent_end':
            messages = record.get('messages')
            last = messages[-1] if isinstance(messages, list) and messages else None
            failed = isinstance(last, dict) and last.get('stopReason') in ('length', 'error', 'aborted')
            return [Event('COMPLETED', {'is_error': failed})]

        # Updates and turn summaries repeat the same assistant content and usage.
        message = record.get('message')
        if kind != 'message_end' or not isinstance(message, dict) or message.get('role') != 'assistant':
            return []
        events = []
        blocks = message.get('content')
        if isinstance(blocks, list):
            for block in blocks:
                if not isinstance(block, dict):
                    continue
                if block.get('type') == 'text' and isinstance(block.get('text'), str):
                    events.append(Event('MESSAGE', {'text': block['text']}))
                elif block.get('type') == 'toolCall':
                    events.append(Event('TOOL_CALL', {
                        'tool_name': block.get('name'), 'tool_input': block.get('arguments', {}),
                        'tool_use_id': block.get('id'),
                    }))
        usage = message.get('usage')
        if isinstance(usage, dict):
            # The supervisor keeps only the last usage snapshot of this attempt.
            # Match Claude: cached_tokens counts hits, not cacheWrite (new entries).
            data = {}
            for key, field in (('input', 'input_tokens'), ('output', 'output_tokens'),
                               ('cacheRead', 'cached_tokens'), ('cacheWrite', 'cache_creation_tokens'),
                               ('reasoning', 'reasoning_tokens')):
                if type(usage.get(key)) in (int, float):
                    data[field] = usage[key]
            cost = usage.get('cost')
            if isinstance(cost, dict) and type(cost.get('total')) in (int, float):
                data['cost_usd'] = cost['total']
            for field, value in data.items():
                self._totals[field] = self._totals.get(field, 0) + value
            events.append(Event('USAGE', {**self._totals, 'usage': usage, 'raw_cumulative': False}))
        if message.get('stopReason') in ('length', 'error', 'aborted') or message.get('errorMessage'):
            events.append(Event('ERROR', {'message': message.get('errorMessage') or message['stopReason']}))
        return events

    def format_permission_response(self, req_id: str, decision: str,
                                   updated_input: Optional[dict] = None) -> Optional[str]:
        return None
