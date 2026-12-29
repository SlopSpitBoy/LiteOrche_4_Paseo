"""Antigravity CLI (`agy`) stream-json adapter.

Verified against agy 1.6.4 help/changelog:
- run: ``agy --model <model-effort> --output-format stream-json --print <prompt>``
- resume: ``--conversation <conversation_id>``
- stream-json lines are ``{"event": <kind>, <kind>: {...}}``; the kind is the
  ``event`` key and the payload is the nested object of the same name.
- events: ``init`` (``conversation_id`` at top level; ``init`` payload has
  model/cwd/tools), ``step_update`` (``text_delta``, ``usage``, ``tool_name``),
  ``result`` (``status``, ``response``, ``usage``, ``denied_actions``,
  ``error``)
- print-mode denials still exit 0 with status SUCCESS and an empty response, so
  they are treated as failures.
- The prompt travels only in argv via ``--print``; stdin is never written.
- A missing or malformed ``result`` event is a failure even when the CLI exits 0.
- The final ``result.response`` replaces intermediate ``text_delta`` text.
- ``--dangerously-skip-permissions`` is added only for the user's global
  ``bypass`` permission choice (``skip_permissions`` option).
"""

import json
from typing import Optional

from .base import Capabilities, Event, ProviderAdapter


EFFORT_LEVELS = ('none', 'low', 'medium', 'high', 'xhigh', 'max')

_USAGE_FIELDS = (
    ('input_tokens', ('input_tokens', 'inputTokens', 'prompt_tokens',
                      'promptTokenCount', 'input')),
    ('output_tokens', ('output_tokens', 'outputTokens', 'candidates_tokens',
                       'candidatesTokenCount', 'output')),
    ('cached_tokens', ('cached_tokens', 'cachedTokens', 'cached',
                       'cache_read_tokens', 'cache_read_input_tokens',
                       'cachedContentTokenCount')),
    ('reasoning_tokens', ('reasoning_tokens', 'reasoningTokens',
                          'thoughts_tokens', 'thinking_tokens')),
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
    data = {'usage': record, 'raw_cumulative': False}
    for field, keys in _USAGE_FIELDS:
        value = _first_number(record, keys)
        if value is not None:
            data[field] = value
    return data


def _resolve_model(model, effort):
    """Return (model_name, effort_flag) without a conflicting combination."""
    if effort is not None:
        effort = str(effort).strip().lower()
        if effort and effort not in EFFORT_LEVELS:
            raise ValueError(
                'Unsupported agy thinking level %r (expected one of %s)'
                % (effort, ', '.join(EFFORT_LEVELS)))
        if not effort:
            effort = None
    if model is not None:
        model = str(model).strip()
        if not model:
            model = None
    if model is None:
        return None, effort
    suffix = None
    if '-' in model:
        base, tail = model.rsplit('-', 1)
        if tail.lower() in EFFORT_LEVELS:
            suffix = tail.lower()
            if effort is not None and effort != suffix:
                raise ValueError(
                    'Conflicting agy model/thinking: model %r already uses thinking '
                    'level %r, but thinking level %r was requested'
                    % (model, suffix, effort))
            return model, None
    if effort is not None:
        return '%s-%s' % (model, effort), None
    return model, None


class AgyAdapter(ProviderAdapter):
    name = 'agy'
    prompt_via_stdin = False
    result_overrides_message = True
    requires_completion_event = True
    capabilities = Capabilities(
        supports_resume=True, supports_live_permission=False,
        supports_retry_approval=False, supports_pretool_hook=False,
        supports_usage_stream=True, supports_steer=True, approval_scope='none',
    )

    def __init__(self):
        self._deltas = ''
        self._last_usage = None

    def build_launch_cmd(self, prompt: str, **options) -> list[str]:
        model, effort = _resolve_model(options.get('model'),
                                       options.get('effort')
                                       if options.get('effort') is not None
                                       else options.get('thinking'))
        cmd = ['agy']
        if model:
            cmd.extend(['--model', model])
        if effort:
            cmd.extend(['--effort', effort])
        cmd.extend(['--output-format', 'stream-json'])
        mode = options.get('mode')
        if mode in ('read-only', 'readonly', 'read_only', 'plan'):
            cmd.extend(['--mode', 'plan'])
        elif mode in ('accept-edits', 'auto'):
            cmd.extend(['--mode', mode])
        if options.get('skip_permissions'):
            cmd.append('--dangerously-skip-permissions')
        cmd.extend(['--print', str(prompt)])
        return cmd

    def build_resume_cmd(self, session_id: str, prompt: str, **options) -> list[str]:
        return self.build_launch_cmd(prompt, **options) + ['--conversation', session_id]

    def parse_line(self, line: str) -> list[Event]:
        try:
            record = json.loads(line)
        except json.JSONDecodeError:
            return []
        if not isinstance(record, dict):
            return []
        kind = record.get('event') or record.get('type')
        if kind == 'result' and not isinstance(record.get('result'), dict):
            message = 'agy result event is missing a nested result object'
            return [
                Event('ERROR', {'reason': 'invalid_result', 'message': message,
                                'status': record.get('status')}),
                Event('COMPLETED', {
                    'result': message,
                    'is_error': True,
                    'status': record.get('status'),
                    'error': message,
                    'denied_actions': [],
                }),
            ]
        payload = record.get(kind) if isinstance(kind, str) else None
        if not isinstance(payload, dict):
            payload = record
        if kind == 'init':
            conversation_id = (payload.get('conversation_id')
                               or payload.get('conversationId')
                               or payload.get('session_id')
                               or record.get('conversation_id')
                               or record.get('conversationId')
                               or record.get('session_id'))
            if isinstance(conversation_id, str) and conversation_id:
                self._deltas = ''
                self._last_usage = None
                return [Event('SESSION_STARTED', {'session_id': conversation_id})]
            return []
        if kind == 'step_update':
            events = []
            usage = payload.get('usage')
            if isinstance(usage, dict) and usage:
                self._last_usage = _usage(usage)
            tool_name = payload.get('tool_name')
            if isinstance(tool_name, str) and tool_name:
                # A tool boundary starts a fresh assistant text segment.
                self._deltas = ''
                events.append(Event('TOOL_CALL', {
                    'tool_name': tool_name,
                    'tool_input': payload.get('tool_input', payload.get('args', {})),
                    'tool_use_id': payload.get('tool_use_id') or payload.get('tool_id')
                    or payload.get('id'),
                }))
            delta = payload.get('text_delta')
            if delta is None:
                delta = payload.get('text')
            if isinstance(delta, str) and delta:
                self._deltas += delta
                events.append(Event('MESSAGE', {'text': self._deltas, 'delta': True}))
            return events
        if kind == 'result':
            events = []
            usage = payload.get('usage')
            if isinstance(usage, dict) and usage:
                self._last_usage = _usage(usage)
                usage_data = self._last_usage
            else:
                usage_data = self._last_usage
            if usage_data and any(key in usage_data for key, _ in _USAGE_FIELDS):
                events.append(Event('USAGE', dict(usage_data)))
            status = payload.get('status')
            response = payload.get('response')
            denied = payload.get('denied_actions')
            error = payload.get('error')
            message = None
            if denied:
                message = (
                    'agy permission denied for actions: %s; this provider has no '
                    'verified per-action retry approval, so the worker failed'
                    % json.dumps(denied, ensure_ascii=False, sort_keys=True))
            elif error not in (None, '', False):
                message = (error if isinstance(error, str)
                           else json.dumps(error, ensure_ascii=False, sort_keys=True))
            elif not (isinstance(status, str) and status.strip().upper() == 'SUCCESS'):
                message = 'agy result status was %r' % (status,)
            elif not (isinstance(response, str) and response.strip()):
                message = 'agy returned an empty response'
            if message is not None:
                events.append(Event('ERROR', {
                    'message': message,
                    'status': status,
                    'denied_actions': denied if isinstance(denied, list) else [],
                    'error': error,
                }))
                result = response if isinstance(response, str) and response.strip() else message
                events.append(Event('COMPLETED', {
                    'result': result,
                    'is_error': True,
                    'status': status,
                    'error': message,
                    'denied_actions': denied if isinstance(denied, list) else [],
                }))
            else:
                events.append(Event('COMPLETED', {
                    'result': response,
                    'is_error': False,
                    'status': status,
                    'denied_actions': [],
                }))
            return events
        return []

    def format_permission_response(self, req_id, decision: str,
                                   updated_input: Optional[dict] = None) -> Optional[str]:
        # Print mode has no live permission channel.
        return None
