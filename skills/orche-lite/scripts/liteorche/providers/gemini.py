"""Gemini CLI stream-json adapter.

Note: the local `gemini` binary is not installed here, so flag names and stream
shapes follow the documented non-interactive stream-json contract and have not
been measured against a live CLI. Unknown flags should stay behind profile
options; non-JSON lines are ignored rather than treated as events.
"""

import json
from typing import Optional

from .base import Capabilities, Event, ProviderAdapter


_USAGE_FIELDS = (
    ('input_tokens', ('input_tokens', 'inputTokens', 'prompt_tokens', 'promptTokenCount')),
    ('output_tokens', ('output_tokens', 'outputTokens', 'candidates_tokens', 'candidatesTokenCount')),
    ('cached_tokens', ('cached_tokens', 'cachedTokens', 'cached', 'cache_read_input_tokens',
                       'cachedContentTokenCount')),
    ('total_tokens', ('total_tokens', 'totalTokens', 'totalTokenCount')),
    ('cost_usd', ('cost_usd', 'costUSD')),
)


def _number(value) -> bool:
    return type(value) in (int, float)


def _first_number(record: dict, keys: tuple) -> Optional[float]:
    for key in keys:
        value = record.get(key)
        if _number(value):
            return value
    return None


def _usage(record: dict) -> dict:
    sources = [record.get(key) for key in ('usage', 'stats', 'result')]
    sources.append(record)
    data = {
        'usage': record.get('stats') if isinstance(record.get('stats'), dict) else (
            record.get('usage') if isinstance(record.get('usage'), dict) else {}),
        # Session totals are unverified; treat stats as per-attempt counters.
        'raw_cumulative': False,
    }
    for field, keys in _USAGE_FIELDS:
        for source in sources:
            if not isinstance(source, dict):
                continue
            value = _first_number(source, keys)
            if value is not None:
                data[field] = value
                break
    return data


def _text_of(record: dict) -> Optional[str]:
    for key in ('content', 'text', 'message', 'delta'):
        value = record.get(key)
        if isinstance(value, str):
            return value
        if isinstance(value, dict):
            inner = value.get('content', value.get('text'))
            if isinstance(inner, str):
                return inner
    return None


class GeminiAdapter(ProviderAdapter):
    name = 'gemini'
    capabilities = Capabilities(
        supports_resume=True, supports_live_permission=False,
        supports_retry_approval=False, supports_pretool_hook=False,
        supports_usage_stream=True, supports_steer=True, approval_scope='none',
    )

    def __init__(self):
        self._deltas = ''

    def build_launch_cmd(self, prompt: str, **options) -> list[str]:
        # Empty -p selects non-interactive mode with piped stdin (not live-tested).
        # Keep prompt text out of argv, particularly for Windows gemini.cmd.
        cmd = ['gemini', '-p', '', '--output-format', 'stream-json']
        if options.get('model'):
            cmd.extend(['--model', options['model']])
        approval_mode = options.get('approval_mode')
        if approval_mode in ('default', 'auto_edit', 'yolo'):
            cmd.extend(['--approval-mode', approval_mode])
        sandbox = options.get('sandbox')
        if sandbox is True or sandbox in ('sandbox-exec', 'docker', 'podman'):
            cmd.append('--sandbox')
        return cmd

    def build_resume_cmd(self, session_id: str, prompt: str, **options) -> list[str]:
        return self.build_launch_cmd(prompt, **options) + ['--resume', session_id]

    def parse_line(self, line: str) -> list[Event]:
        try:
            record = json.loads(line)
        except json.JSONDecodeError:
            return []
        if not isinstance(record, dict):
            return []
        kind = record.get('type')
        if kind in ('init', 'session'):
            session_id = record.get('session_id') or record.get('sessionId')
            if isinstance(session_id, str) and session_id:
                return [Event('SESSION_STARTED', {'session_id': session_id})]
            return []
        if kind == 'error':
            return [Event('ERROR', record)]
        if kind in ('tool_call', 'tool_use', 'tool_result'):
            self._deltas = ''
        if kind in ('message', 'assistant', 'delta'):
            if record.get('role') not in (None, 'assistant'):
                self._deltas = ''
                return []
            text = _text_of(record)
            if not isinstance(text, str):
                return []
            delta = kind == 'delta' or record.get('delta') is True
            self._deltas = self._deltas + text if delta else ''
            return [Event('MESSAGE', {'text': self._deltas if delta else text, 'delta': delta})]
        if kind in ('tool_call', 'tool_use'):
            return [Event('TOOL_CALL', {
                'tool_name': record.get('tool_name') or record.get('name'),
                'tool_input': record.get('args', record.get('input', record.get('parameters', {}))),
                'tool_use_id': record.get('tool_id') or record.get('id'),
            })]
        if kind in ('result', 'stats', 'usage'):
            usage = _usage(record)
            # An empty result must not replace an earlier stats snapshot.
            events = [Event('USAGE', usage)] if any(k in usage for k, _ in _USAGE_FIELDS) else []
            if kind == 'result':
                status = record.get('status')
                is_error = record.get('is_error')
                if is_error is None:
                    is_error = status == 'error'
                events.append(Event('COMPLETED', {
                    'result': record.get('response', record.get('result')),
                    'is_error': bool(is_error),
                    'status': status,
                }))
            return events
        return []

    def format_permission_response(self, req_id, decision: str,
                                   updated_input: Optional[dict] = None) -> Optional[str]:
        # No live permission channel is implemented for the stream-json CLI.
        return None
