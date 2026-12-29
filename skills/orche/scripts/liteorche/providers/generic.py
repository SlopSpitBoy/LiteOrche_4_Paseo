"""Config-only adapter for headless CLIs declared in the user-global ``providers`` map.

The spec is data only: argv lists with fixed placeholders and, for jsonl, equality
rules with dotted field paths. No expressions, regex rules or code.
"""

import json
import re

from .base import Capabilities, Event, ProviderAdapter

_ARG_KEYS = {'command': None, 'write_args': None, 'read_only_args': None,
             'model_args': '{model}', 'thinking_args': '{thinking}',
             'resume_args': '{session_id}'}
_USAGE_FIELDS = ('input_tokens', 'output_tokens', 'cached_tokens', 'reasoning_tokens',
                 'total_tokens', 'cost_usd')
_FIELDS = {
    'SESSION_STARTED': ('session_id',),
    'MESSAGE': ('text',),
    'TOOL_CALL': ('tool_name', 'tool_input', 'tool_use_id'),
    'USAGE': _USAGE_FIELDS,
    'COMPLETED': ('result', 'error'),
    'ERROR': ('message',),
}
_MISSING = object()


def _get(record, path):
    if path in record:
        return record[path]
    for part in path.split('.'):
        if not isinstance(record, dict) or part not in record:
            return _MISSING
        record = record[part]
    return record


def _matches(record, expected):
    for path, value in expected.items():
        found = _get(record, path)
        if type(found) is not type(value) or found != value:
            return False
    return True


def _require(condition, message):
    if not condition:
        raise ValueError(message)


def _is_condition(value):
    return isinstance(value, dict) and bool(value) and all(
        item is None or type(item) in (str, int, float, bool) for item in value.values())


def validate_spec(spec):
    """Raise ValueError with a readable reason unless the provider spec is valid."""
    _require(isinstance(spec, dict), 'spec must be an object')
    unknown = set(spec) - set(_ARG_KEYS) - {'format', 'events'}
    _require(not unknown, 'unknown field: ' + ', '.join(sorted(unknown)))
    for key in ('command', 'write_args', 'format'):
        _require(key in spec, 'missing field: ' + key)
    for key, placeholder in _ARG_KEYS.items():
        if key not in spec:
            continue
        args = spec[key]
        _require(isinstance(args, list) and all(isinstance(a, str) and a for a in args),
                 key + ' must be a list of non-empty strings (argv, not a shell string)')
        # An empty read_only_args would claim a restriction that does not exist.
        _require(args or key == 'write_args', key + ' must not be empty')
        used = {name for arg in args for name in re.findall(r'\{[A-Za-z_]+\}', arg)}
        _require(used <= {placeholder}, '%s may only use %s' %
                 (key, placeholder or 'no placeholders'))
        _require(not placeholder or placeholder in used, '%s must use %s' % (key, placeholder))
    _require(not spec['command'][0].startswith('-'), 'command must start with an executable')
    _require(spec['format'] in ('text', 'jsonl'), 'format must be "text" or "jsonl"')
    if spec['format'] == 'text':
        _require('events' not in spec, 'events apply to jsonl only')
        _require('resume_args' not in spec, 'resume_args require jsonl (session ID)')
        return
    rules = spec.get('events')
    _require(isinstance(rules, list) and rules, 'jsonl needs a non-empty events list')
    for index, rule in enumerate(rules):
        where = 'events[%d]' % index
        _require(isinstance(rule, dict), where + ' must be an object')
        kind = rule.get('emit')
        _require(isinstance(kind, str) and kind in _FIELDS,
                 where + '.emit must be one of ' + ', '.join(_FIELDS))
        allowed = {'match', 'emit', 'fields'}
        allowed |= {'sum', 'cumulative'} if kind == 'USAGE' else {'success'} if kind == 'COMPLETED' else set()
        _require(set(rule) <= allowed, where + ' has an unknown field')
        _require(_is_condition(rule.get('match')), where + '.match must map keys to values')
        _require('success' not in rule or _is_condition(rule['success']),
                 where + '.success must map keys to values')
        _require(isinstance(rule.get('sum', False), bool), where + '.sum must be true or false')
        _require(isinstance(rule.get('cumulative', False), bool),
                 where + '.cumulative must be true or false')
        _require(not (rule.get('sum') and rule.get('cumulative')),
                 where + ' cannot set both sum and cumulative')
        fields = rule.get('fields', {})
        _require(isinstance(fields, dict) and set(fields) <= set(_FIELDS[kind])
                 and all(isinstance(path, str) and path for path in fields.values()),
                 '%s.fields may only map %s to dotted paths' % (where, ', '.join(_FIELDS[kind])))
    _require(len({rule.get('cumulative', False) for rule in rules
                  if rule['emit'] == 'USAGE'}) <= 1, 'USAGE rules must agree on cumulative')
    _require(any(rule['emit'] == 'COMPLETED' for rule in rules),
             'jsonl needs a COMPLETED rule')
    _require('resume_args' not in spec or any(
        'session_id' in rule.get('fields', {}) for rule in rules if
        rule['emit'] == 'SESSION_STARTED'),
        'resume_args need a SESSION_STARTED rule with a session_id field')


def _fill(args, placeholder, value):
    value = str(value)
    if not value or value.startswith('-'):
        raise ValueError('Invalid value for ' + placeholder)
    return [arg.replace(placeholder, value) for arg in args]


class GenericAdapter(ProviderAdapter):
    prompt_via_stdin = True
    capabilities = None
    name = None
    # Field mappings are user-written, so the supervisor trusts them less than built-ins.
    redact_session_id = True
    completion_is_final = True
    records_total_tokens = True

    def __init__(self, name, spec):
        self.name = name
        self.spec = spec
        jsonl = spec['format'] == 'jsonl'
        self.requires_completion_event = jsonl
        self.result_overrides_message = jsonl
        self.keep_blank_lines = not jsonl
        self.capabilities = Capabilities(
            supports_resume='resume_args' in spec,
            supports_steer='resume_args' in spec,
            supports_usage_stream=any(r['emit'] == 'USAGE' for r in spec.get('events', ())))
        self._lines = []
        self._usage = {}
        self._failed = False

    def build_launch_cmd(self, prompt: str, **options) -> list[str]:
        return self._build(options, [])

    def _build(self, options, resume):
        cmd = list(self.spec['command'])
        for option, key, placeholder in (('model', 'model_args', '{model}'),
                                         ('effort', 'thinking_args', '{thinking}')):
            value = options.get(option)
            if value is None or value == '':
                continue
            if key not in self.spec:
                raise ValueError('Provider %s has no %s' % (self.name, key))
            cmd.extend(_fill(self.spec[key], placeholder, value))
        cmd.extend(resume)
        if options.get('read_only'):
            if 'read_only_args' not in self.spec:
                raise ValueError('Cannot enforce read-only mode for ' + self.name)
            cmd.extend(self.spec['read_only_args'])
        else:
            cmd.extend(self.spec['write_args'])
        return cmd

    def build_resume_cmd(self, session_id: str, prompt: str, **options) -> list[str]:
        if 'resume_args' not in self.spec:
            raise ValueError('Provider does not support resume: ' + self.name)
        return self._build(options, _fill(self.spec['resume_args'], '{session_id}', session_id))

    def parse_line(self, line: str) -> list[Event]:
        if self.spec['format'] == 'text':
            self._lines.append(line)
            return [Event('MESSAGE', {'text': line})] if line else []
        try:
            record = json.loads(line)
        except json.JSONDecodeError:
            return []
        if not isinstance(record, dict):
            return []
        for rule in self.spec['events']:
            if _matches(record, rule['match']):
                return self._emit(rule, record)
        return []

    def _emit(self, rule, record):
        kind = rule['emit']
        data = {}
        for field, path in rule.get('fields', {}).items():
            value = _get(record, path)
            if value is not _MISSING and value is not None:
                data[field] = value
        if kind == 'SESSION_STARTED':
            session = data.get('session_id')
            return [Event(kind, data)] if isinstance(session, str) and session else []
        if kind == 'MESSAGE':
            return [Event(kind, data)] if isinstance(data.get('text'), str) else []
        if kind == 'TOOL_CALL':
            return [Event(kind, data)]
        if kind == 'USAGE':
            numbers = {k: v for k, v in data.items() if type(v) in (int, float)}
            if not numbers:
                return []
            if rule.get('sum'):
                for key, value in numbers.items():
                    self._usage[key] = self._usage.get(key, 0) + value
            else:
                self._usage.update(numbers)
            return [Event(kind, dict(self._usage, raw_cumulative=rule.get('cumulative', False)))]
        result = data.get('result') if isinstance(data.get('result'), str) else ''
        failed = kind == 'ERROR' or not _matches(record, rule.get('success', {}))
        self._failed = self._failed or failed
        if not self._failed:
            return [Event('COMPLETED', {'result': result, 'is_error': False})]
        message = data.get('message', data.get('error')) or (
            self.name + ' reported a failed run')
        message = message if isinstance(message, str) else json.dumps(message, ensure_ascii=False)
        return [Event('ERROR', {'message': message}),
                Event('COMPLETED', {'result': result or message, 'is_error': True,
                                    'error': message})]

    def final_text(self):
        """Whole stdout for text format; jsonl takes it from the COMPLETED rule."""
        return '\n'.join(self._lines).strip('\n')

    def format_permission_response(self, req_id, decision, updated_input=None):
        return None
