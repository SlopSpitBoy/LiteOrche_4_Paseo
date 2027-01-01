"""Opt-in installation of session guards, preserving user-owned settings."""

import hashlib
import json
import os
from pathlib import Path
import re
import shlex
import stat
import sys
import tempfile

from .hook_guard import MARKER_FLAG

HARNESSES = ('claude', 'codex', 'agy', 'pi')
SOURCE = Path(__file__).with_name('orche-lite-guard.ts')
KEY = 'orche-lite-guard'
MATCHERS = {
    'claude': '^(Agent|Task|TeamCreate)$',
    'codex': '^(spawn_agent|collaborationspawn_agent)$',
    'agy': '^(invoke_subagent|define_subagent|swarm|run_workflow)$',
}


def target(harness):
    if harness == 'claude':
        return Path(os.getenv('CLAUDE_CONFIG_DIR') or '~/.claude').expanduser() / 'settings.json'
    if harness == 'codex':
        return Path(os.getenv('CODEX_HOME') or '~/.codex').expanduser() / 'hooks.json'
    if harness == 'agy':
        return Path.home() / '.gemini' / 'config' / 'hooks.json'
    if harness == 'pi':
        return Path(os.getenv('PI_CODING_AGENT_DIR') or '~/.pi/agent').expanduser() / 'extensions' / SOURCE.name
    raise ValueError(f'Unknown harness: {harness}')


def build_command(harness, event, *, executable=None, script=None, windows=None):
    if harness not in MATCHERS or event not in ('prompt', 'pre-tool'):
        raise ValueError('Invalid guard harness or event')
    if windows is None:
        windows = os.name == 'nt'
    argv = [str(sys.executable if executable is None else executable),
            str(Path(__file__).with_name('hook_guard.py').resolve() if script is None else script),
            MARKER_FLAG, '--harness', harness, '--event', event]
    if any(not arg or re.search(r'''["'`$%!;&|<>()^\n\r\0]''', arg) for arg in argv):
        raise ValueError('Unsafe shell character or empty path in guard hook command')
    return ' '.join(f'"{arg}"' for arg in argv) if windows else shlex.join(argv)


def _groups(harness, **paths):
    def handler(event):
        cmd = build_command(harness, event, **paths)
        result = {'type': 'command', 'command': cmd}
        if harness == 'codex':
            result['timeoutSec'] = 10
            if os.name == 'nt':
                result['commandWindows'] = cmd
        else:
            result['timeout'] = 10
        return result

    prompt = handler('prompt')
    pre = {'matcher': MATCHERS[harness], 'hooks': [handler('pre-tool')]}
    if harness == 'agy':
        return {'enabled': True, 'PreInvocation': [prompt], 'PreToolUse': [pre]}
    return {'UserPromptSubmit': [{'hooks': [prompt]}], 'PreToolUse': [pre]}


def _read(path):
    if path.parent.exists() and not path.parent.is_dir():
        raise ValueError(f'Not a directory: {path.parent}')
    if path.parent.is_symlink() or path.is_symlink():
        raise ValueError(f'Refusing a symlink in guard path: {path}')
    try:
        if not stat.S_ISREG(path.lstat().st_mode):
            raise ValueError(f'Not a regular file: {path}')
        return path.read_bytes()
    except FileNotFoundError:
        return None


def _unique(pairs):
    doc = dict(pairs)
    if len(doc) != len(pairs):
        raise ValueError('Duplicate JSON keys in hook configuration')
    return doc


def _invalid(value):
    raise ValueError(f'Invalid JSON value: {value}')


def _with_header(body):
    return b'// orche-lite-guard sha256: ' + hashlib.sha256(body).hexdigest().encode('ascii') + b'\n' + body


def _owned(doc):
    hooks = doc.get('hooks', {})
    if not isinstance(hooks, dict):
        raise ValueError('Expected a hooks object')
    owned = {}
    for event, groups in hooks.items():
        if not isinstance(groups, list):
            raise ValueError(f'Expected a hook list for {event}')
        for group in groups:
            if not isinstance(group, dict):
                raise ValueError(f'Invalid hook group for {event}')
            if MARKER_FLAG in json.dumps(group):
                owned.setdefault(event, []).append(group)
    return owned


def _same(actual, expected):
    # JSON booleans and numbers must not compare equal (True == 1 in Python).
    return json.dumps(actual, sort_keys=True) == json.dumps(expected, sort_keys=True)


def _json_state(harness, doc):
    if harness == 'agy':
        if KEY not in doc:
            return 'missing'
        owned = doc[KEY]
    else:
        owned = _owned(doc)
        if not owned:
            return 'missing'
    if _same(owned, _groups(harness)):
        return 'installed'
    # Only accept an older installation if both commands can be reproduced
    # exactly from the same two paths. Never execute a stored command.
    try:
        handler = (owned['PreInvocation'][0] if harness == 'agy'
                   else owned['UserPromptSubmit'][0]['hooks'][0])
        command = handler['command']
        if not isinstance(command, str):
            return 'modified'
        args = re.findall(r'"([^"]*)"', command) if os.name == 'nt' else shlex.split(command)
        previous = _groups(harness, executable=args[0], script=args[1])
        if _same(owned, previous):
            return 'outdated'
    except (IndexError, KeyError, TypeError, ValueError):
        pass
    return 'modified'


def _inspect(harness, old):
    if old is None:
        return 'missing', {}
    if harness == 'pi':
        body = old.partition(b'\n')[2]
        if old != _with_header(body):
            return 'modified', None
        return ('installed' if body == SOURCE.read_bytes() else 'outdated'), None
    try:
        doc = json.loads(old.decode('utf-8-sig'), object_pairs_hook=_unique, parse_constant=_invalid)
        if not isinstance(doc, dict):
            raise ValueError('Expected a JSON object for guard configuration')
        return _json_state(harness, doc), doc
    except RecursionError as exc:
        raise ValueError('Hook configuration nested too deeply') from exc


def status(harness):
    try:
        return _inspect(harness, _read(target(harness)))[0]
    except (ValueError, OSError):
        return 'modified'


def all_status():
    return {name: status(name) for name in HARNESSES}


def detected_harnesses(detect_fn):
    return [name for name in HARNESSES if detect_fn(name)]


def eligible_harnesses(detect_fn):
    return [name for name in detected_harnesses(detect_fn) if status(name) in ('missing', 'outdated')]


def _render(harness, doc, install):
    if harness == 'pi':
        return _with_header(SOURCE.read_bytes()) if install else None
    if harness == 'agy':
        if install:
            doc[KEY] = _groups(harness)
        else:
            del doc[KEY]
    else:
        hooks = doc.setdefault('hooks', {})
        owned = _owned(doc)
        for event, groups in _groups(harness).items():
            entries = hooks.setdefault(event, [])
            if event in owned:
                index = entries.index(owned[event][0])
                entries[index:index + 1] = groups if install else []
                if not entries:
                    del hooks[event]
            elif install:
                entries.extend(groups)
        if not hooks:
            del doc['hooks']
    return (json.dumps(doc, indent=2, ensure_ascii=False, allow_nan=False) + '\n').encode('utf-8')


def _write(path, old, new):
    if new is None:
        if _read(path) != old:
            raise ValueError(f'Guard changed before removal: {path}')
        path.unlink()
        return
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    tmp = tempfile.NamedTemporaryFile(dir=path.parent, delete=False)
    try:
        with tmp:
            tmp.write(new)
        if _read(path) != old:
            raise ValueError(f'Hook configuration changed before write: {path}')
        if old is None:
            os.link(tmp.name, path)
        else:
            os.replace(tmp.name, path)
    finally:
        Path(tmp.name).unlink(missing_ok=True)


def manage(harness, action, dry_run=False, *, result_only=False):
    if action not in ('install', 'remove'):
        raise ValueError('Expected install or remove')
    path = target(harness)
    old = _read(path)
    state, doc = _inspect(harness, old)
    if state == 'modified':
        raise ValueError(f'Refusing to change modified {harness} guard hooks: {path}')
    if action == 'remove' and state == 'missing':
        return f'{harness} guard hooks already missing: {path}'
    note = ''
    if action == 'install' and harness == 'codex':
        note = (
            '\nNOTICE: (ko) Codex에서 /hooks를 실행해 새 orche-lite 훅을 승인하세요. '
            'ChatGPT 데스크톱 앱 채팅에서는 /hooks가 열리지 않습니다. 터미널에서 codex를 실행하고 /hooks를 한 번 입력하세요.'
            '\nNOTICE: (en) Run /hooks in Codex to approve the new orche-lite hooks. '
            'ChatGPT desktop app chat cannot open /hooks; run codex in a terminal and enter /hooks once.'
        )
    if action == 'install' and state == 'installed':
        return 'unchanged' if result_only else f'{harness} guard hooks already installed: {path}' + note
    new = _render(harness, doc, action == 'install')
    if action == 'install' and state == 'outdated':
        action = 'update'
    if dry_run:
        return f'Would {action} {harness} guard hooks: {path}' + note
    _write(path, old, new)
    result = {'install': 'installed', 'update': 'updated', 'remove': 'removed'}[action]
    return result if result_only else f'{harness} guard hooks {result}: {path}' + note
