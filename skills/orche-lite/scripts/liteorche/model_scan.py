"""Prompt-free model discovery, isolated from the calling workspace."""

import json
import os
import re
import shutil
import subprocess
import tempfile
import threading
import time
from contextlib import contextmanager

from .platform_compat import _windows_job, clean_env, terminate_process_tree


TIMEOUT = 15
_LIST = {'pi': ['--list-models'], 'agy': ['models'], 'codex': ['debug', 'models'],
         'grok': ['models'], 'amp': ['models', '--json'], 'aider': ['--list-models', '/']}
_ACP = {'dsh': ['--profile', 'acp'], 'kimi': ['acp'], 'goose': ['acp'],
        'opencode': ['acp'], 'vibe': [], **dict.fromkeys(('gemini', 'copilot', 'qwen', 'cline'), ['--acp'])}
_CLAUDE = ['-p', '--input-format', 'stream-json', '--output-format', 'stream-json', '--verbose']


REASONING_LEVELS = ('low', 'medium', 'high', 'xhigh')


class Unavailable(Exception):
    pass


def strip_reasoning_level(model):
    """Drop a trailing reasoning-level suffix such as '-high'."""
    if '-' in model:
        base, tail = model.rsplit('-', 1)
        if base and tail.lower() in REASONING_LEVELS:
            return base
    return model


TOP = ('opus', 'astra', 'neon', 'carbon', 'fable', 'muse-wonder-full', 'muse-wonder')
MID = ('terra', 'sol', 'astra', 'sonnet', 'helium', 'deepseek-flash', 'grok',
       'muse-spark', 'muse-wonder', 'kimi', 'qwen', 'glm')
LOW = ('haiku', 'helium', 'terra', 'luna')
_MAKERS = {family: maker for maker, families in {
    'anthropic': ('opus', 'sonnet', 'haiku', 'fable'),
    'openai': ('astra', 'terra', 'sol', 'luna'),
    'google': ('neon', 'carbon', 'helium'),
    'deepseek': ('deepseek-flash',),
    'muse': ('muse-wonder-full', 'muse-wonder', 'muse-spark'),
}.items() for family in families}


def _undated(model):
    name = strip_reasoning_level(model).rsplit('/', 1)[-1].lower()
    return re.sub(r'[-_.:@]20\d{2}[-_.]?\d{2}[-_.]?\d{2}$', '', name)


def family(model):
    words = re.findall('[a-z]+', _undated(model))
    if 'muse' in words:
        if 'wonder' in words:
            return 'muse-wonder-full' if 'full' in words else 'muse-wonder'
        if 'spark' in words:
            return 'muse-spark'
    if 'deepseek' in words and 'flash' in words:
        return 'deepseek-flash'
    return next((word for word in words if word in TOP + MID + LOW), '')


def maker(model):
    kind = family(model)
    if kind:
        return _MAKERS.get(kind, kind)
    prefix = re.split('[^a-z]', _undated(model), maxsplit=1)[0]
    return {'claude': 'anthropic', 'gpt': 'openai', 'gemini': 'google',
            'deepseek': 'deepseek'}.get(prefix, '')


def _model_kind(model):
    # Sizes distinguish variants. Only collapse unmodified aliases such as opus.
    name = re.sub(r'\b(qwen|glm|grok|kimi)\d+', r'\1', _undated(model))
    tokens = re.split(r'[^0-9a-z]+', name)
    kind = '-'.join(t for t in tokens if t and not re.fullmatch(r'v?\d+', t))
    series = family(model)
    if series and kind in (f'claude-{series}', f'gpt-{series}', f'gemini-{series}'):
        return series
    return kind


def _model_version(model):
    name = re.sub(r'\b\d+(?:\.\d+)?b\b', '', _undated(model))
    return tuple(int(part) for part in re.findall(r'\d+', name))


def latest_models(models):
    """One latest model per kind, without dropping any kind; levels are merged."""
    chosen = {}
    for raw in models:
        if not isinstance(raw, str) or not raw.strip():
            continue
        base = strip_reasoning_level(raw.strip())
        connection, _, name = base.rpartition('/')
        key = (connection, _model_kind(base) or name.lower())
        rank = (_model_version(base), name.lower() == _undated(base))
        if key not in chosen or rank > chosen[key][0]:
            chosen[key] = (rank, base)
    return [base for _, base in chosen.values()]


def wizard_groups(catalog, review):
    groups = {}
    for tool, models in catalog.items():
        if tool in ('codex-auto-review', 'omp') or isinstance(models, str):
            continue
        for model in latest_models(models):
            if model == 'codex-auto-review' or (review and family(model) == 'deepseek-flash'):
                continue
            connection = model.partition('/')[0] if '/' in model else ''
            group = f'{tool}/{connection}' if connection else tool
            groups.setdefault(group, []).append(f'{tool}:{model}')
    return groups


def shortlist(groups, tier):
    """Keep one current version per family and connection; prefer native tools to Pi."""
    rows = {}
    for group, choices in groups.items():
        for value in choices:
            tool, model = value.split(':', 1)
            series = family(model)
            version = _model_version(model)
            if series not in tier or (tier == MID and series == 'astra' and version < (6, 3)):
                continue
            kind = _model_kind(model)
            key = (group, series)
            rank = (version, kind == series)
            if key not in rows or rank > rows[key][0]:
                rows[key] = (rank, value, tool, kind)
    native = {(kind, rank[0]) for rank, _, tool, kind in rows.values() if tool != 'pi'}
    return [value for (version, _), value, tool, kind in rows.values()
            if tool != 'pi' or not any(k == kind and (not v or not version or v == version)
                                       for k, v in native)]


def recommendations(choices, preferred, workers):
    excluded = {maker(value.partition(':')[2]) for value in workers}
    marked, makers = set(), set()
    for value in preferred or choices:
        if value not in choices:
            continue
        model = value.partition(':')[2]
        company = maker(model)
        if not company or company in makers or company in excluded or family(model) == 'fable':
            continue
        marked.add(value)
        makers.add(company)
        if len(marked) == 2:
            break
    return marked


def _reason(text, fallback):
    if re.search(r'authentication required|not signed in|not authenticated|missing api key|'
                 r'please (?:log|sign) in|unauthorized', text, re.I):
        return 'Authentication required'
    if re.search(r'(?im)^\s*no (?:available )?models\b', text):
        return 'empty model list'
    if re.search(r'unknown (?:command|option)|unrecognized subcommand', text, re.I):
        return 'no listing method'
    return fallback


def _request(proc, message):
    proc.stdin.write(json.dumps(message) + '\n')
    proc.stdin.flush()
    for line in proc.stdout:
        try:
            reply = json.loads(line)
        except ValueError:
            if reason := _reason(line, None):
                raise Unavailable(reason)
            continue
        if not isinstance(reply, dict):
            continue
        if 'request_id' in message:
            if reply.get('type') != 'control_response':
                continue
            response = reply['response']
            if response.get('request_id') != message['request_id']:
                continue
            if response.get('subtype') == 'error':
                raise Unavailable(_reason(str(response), 'initialization failed'))
            return response['response']
        if reply.get('id') != message['id'] or 'method' in reply:
            continue
        if 'error' in reply:
            error = reply['error']
            if error.get('code') == -32000:
                raise Unavailable('Authentication required')
            raise Unavailable(_reason(str(error), 'ACP request failed'))
        return reply['result']
    raise Unavailable('no response')


def _options(entries):
    for entry in entries:
        if 'options' in entry:
            yield from _options(entry['options'])
        elif 'value' in entry:
            yield entry['value']


def _interactive(name, proc, cwd):
    if name == 'claude':
        response = _request(proc, {'type': 'control_request', 'request_id': 'm',
                                   'request': {'subtype': 'initialize'}})
        entries = response.get('models', [])
        others = {e.get(key) for e in entries if e.get('value') != 'default'
                  for key in ('resolvedModel', 'value') if e.get(key)}
        models = []
        for entry in entries:
            resolved = entry.get('resolvedModel')
            value = resolved if isinstance(resolved, str) and resolved.strip() else entry.get('value')
            if not isinstance(value, str) or not value:
                continue
            if entry.get('value') == 'default' and resolved in others:
                continue
            if value not in models:
                models.append(value)
        return models
    _request(proc, {'jsonrpc': '2.0', 'id': 1, 'method': 'initialize',
                    'params': {'protocolVersion': 1, 'clientCapabilities': {}}})
    session = _request(proc, {'jsonrpc': '2.0', 'id': 2, 'method': 'session/new',
                              'params': {'cwd': cwd, 'mcpServers': []}})
    models = [value for item in session.get('configOptions') or [] if item.get('category') == 'model'
              for value in _options(item.get('options', []))]
    models.extend(m.get('modelId') for m in (session.get('models') or {}).get('availableModels', []))
    if name == 'dsh':
        for index, value in enumerate(models):
            if isinstance(value, str) and value.startswith('['):
                models[index] = json.loads(value)[-1]
    return models


def _listed(name, text):
    if name == 'codex':
        return [m.get('slug') for m in json.loads(text)['models'] if m.get('visibility') == 'list']
    if name == 'amp':
        data = json.loads(text)
        entries = data['models'] if isinstance(data, dict) else data
        return [m if isinstance(m, str) else m.get('id') or m.get('model') or m.get('name') for m in entries]
    models = []
    header = False
    for line in re.sub(r'\x1b\[[0-9;]*m', '', text).splitlines():
        parts = line.split()
        if not parts:
            continue
        if name == 'pi':
            if line.lower().split()[:2] == ['provider', 'model']:
                header = True
            elif header and len(parts) >= 2:
                models.append('/'.join(parts[:2]))
        elif name in ('grok', 'aider'):
            # Aider matches substrings; every provider-qualified ID contains a slash.
            if parts[0] in ('*', '-') and len(parts) > 1:
                models.append(parts[1])
        elif parts[0].lower() not in ('model', 'models', 'id', 'name', 'model_id', 'model-id', 'available'):
            if not parts[0].lower().startswith('fetching') and re.fullmatch(r'[\w][\w./:@+-]*', parts[0]):
                models.append(parts[0])
    return models


def _probe(name, exe, cwd, env, stderr, job):
    flags = _CLAUDE if name == 'claude' else _LIST.get(name, _ACP.get(name))
    if flags is None:
        raise Unavailable('no listing method')
    options = {'start_new_session': True}
    if os.name == 'nt':
        options = {'creationflags': subprocess.CREATE_NO_WINDOW | subprocess.CREATE_NEW_PROCESS_GROUP
                   | (job.CREATE_SUSPENDED if job else 0)}
    with subprocess.Popen([exe, *flags], cwd=cwd, env=clean_env(env), encoding='utf-8', errors='replace',
                          stdin=subprocess.DEVNULL if name in _LIST else subprocess.PIPE,
                          stdout=subprocess.PIPE, stderr=stderr, **options) as proc:
        def stop():
            try:
                if not job or not job.terminate():
                    terminate_process_tree(proc.pid)
            finally:
                if proc.poll() is None:
                    proc.kill()

        expired = False

        def timeout():
            nonlocal expired
            expired = True
            stop()

        timer = threading.Timer(TIMEOUT, timeout)
        try:
            if job:
                job.start(proc)
            timer.start()
            if name not in _LIST:
                return _interactive(name, proc, cwd)
            text = proc.stdout.read()
            if proc.wait():
                raise Unavailable(_reason(text, f'exit {proc.returncode}'))
            if name not in ('codex', 'amp') and (reason := _reason(text, None)):
                raise Unavailable(reason)
            models = _listed(name, text)
            if not models:
                raise Unavailable(_reason(text, 'empty model list'))
            return models
        finally:
            timer.cancel()
            if timer.ident is not None:
                timer.join()
            if expired:
                raise Unavailable('timed out') from None
            stop()


@contextmanager
def _scan_directory():
    if os.name != 'nt':
        with tempfile.TemporaryDirectory() as cwd:
            yield cwd
        return
    cwd = tempfile.mkdtemp()
    try:
        yield cwd
    finally:
        # Windows may release a terminated CLI's working directory asynchronously.
        for attempt in range(4):
            try:
                shutil.rmtree(cwd)
                break
            except FileNotFoundError:
                break
            except PermissionError:
                if attempt < 3:
                    time.sleep(0.05 * 2 ** attempt)


def scan(name, exe, env):
    with _scan_directory() as cwd, tempfile.TemporaryFile() as stderr:
        job = _windows_job() if os.name == 'nt' else None
        try:
            values = _probe(name, exe, cwd, env, stderr, job)
            models = list(dict.fromkeys(v for v in values if isinstance(v, str) and v.strip() and v.isprintable()))
            if models:
                return models
            raise Unavailable('empty model list')
        except (Unavailable, OSError, ValueError, KeyError, TypeError, AttributeError, IndexError) as exc:
            if isinstance(exc, Unavailable) and str(exc) == 'timed out':
                return 'timed out'
            stderr.seek(0)
            reason = str(exc) if isinstance(exc, Unavailable) else 'invalid response'
            if isinstance(exc, OSError):
                reason = 'process error'
            return _reason(stderr.read().decode('utf-8', 'replace'), reason)
        finally:
            if job:
                job.close()
