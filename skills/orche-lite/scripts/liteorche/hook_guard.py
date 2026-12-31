"""Standalone session guard. Never record the prompt or tool arguments."""

import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import sys
import tempfile
import time

MARKER_FLAG = '--orche-lite-guard-hook'
BLOCKED_TOOLS = {
    'claude': frozenset({'Agent', 'Task', 'TeamCreate'}),
    'codex': frozenset({'spawn_agent', 'collaborationspawn_agent'}),
    'agy': frozenset({'invoke_subagent', 'define_subagent', 'swarm', 'run_workflow'}),
    'pi': frozenset({'subagent', 'spawn_agent', 'Agent', 'Task', 'Explore', 'swarm', 'run_workflow'}),
}


def classify_prompt(text, harness):
    if not isinstance(text, str):
        return 'none'
    parts = text.strip().split(None, 1)
    prefixes = ('/orche-lite', '$orche-lite')
    if harness == 'pi':
        prefixes += ('/skill:orche-lite',)
    if not parts or parts[0] not in prefixes:
        return 'none'
    rest = parts[1].lower() if len(parts) > 1 else ''
    if rest == '--off':
        return 'deactivate'
    return 'noop' if rest in ('help', '도움말') else 'activate'


def _refresh(path, now):
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    tmp = tempfile.NamedTemporaryFile(mode='w', encoding='utf-8', dir=path.parent, delete=False)
    try:
        with tmp:
            json.dump({'updated_at': now}, tmp)
        os.replace(tmp.name, path)
    finally:
        Path(tmp.name).unlink(missing_ok=True)


def _prune(directory, now):
    for path in directory.glob('*.json'):
        if not re.fullmatch(r'[0-9a-f]{64}\.json', path.name):
            continue
        try:
            if path.is_symlink() or not path.is_file():
                continue
            data = json.loads(path.read_text(encoding='utf-8'))
            if (isinstance(data, dict) and type(data.get('updated_at')) is int
                    and data['updated_at'] < now - 30 * 86400):
                path.unlink()
        except (OSError, ValueError, RecursionError):
            continue


def _deny(harness, reason):
    if harness == 'agy':
        return {'decision': 'deny', 'reason': reason}
    return {'hookSpecificOutput': {'hookEventName': 'PreToolUse', 'permissionDecision': 'deny',
                                   'permissionDecisionReason': reason}}


def handle_event(harness, event, payload, *, env=None, state_dir=None):
    if not isinstance(payload, dict) or harness not in BLOCKED_TOOLS:
        return {}
    env = env or os.environ
    agy = harness == 'agy'
    if event == 'pre-tool':
        call = payload.get('toolCall') if agy else payload
        if not isinstance(call, dict):
            return {}
        name = call.get('name' if agy else 'tool_name')
        if not isinstance(name, str) or name not in BLOCKED_TOOLS[harness]:
            return {}
        if env.get('LITEORCHE_WORKER') == '1':
            return _deny(harness, 'An orche worker cannot start nested agents. Return to the coordinator.')
    elif event != 'prompt' or (agy and payload.get('invocationNum', 0) != 0):
        return {}

    session = payload.get('conversationId' if agy else 'session_id')
    if not isinstance(session, str) or not session.strip():
        return {}
    try:
        if state_dir is None:
            home = env.get('LITEORCHE_HOME')
            root = Path(home).expanduser() if home else Path.home() / '.liteorche'
            state_dir = root / 'state' / 'hook-sessions'
        key = hashlib.sha256(f'{harness}\0{session}'.encode('utf-8')).hexdigest()
        path = Path(state_dir) / (key + '.json')
        if event == 'pre-tool':
            if path.is_file() and not path.is_symlink() and os.access(path, os.R_OK):
                return _deny(harness, '/orche-lite is active. Use orche workers or send /orche-lite --off '
                             'to disable the guard in this session.')
            return {}
        action = classify_prompt(payload.get('lastUserInput' if agy else 'prompt'), harness)
        if action == 'deactivate':
            path.unlink(missing_ok=True)
        elif action == 'activate' or path.is_file():
            now = int(time.time())
            _refresh(path, now)
            if action == 'activate':
                _prune(path.parent, now)
    except (OSError, ValueError, RuntimeError):
        pass
    return {}


def _invalid_constant(value):
    raise ValueError('Invalid JSON constant')


def main(argv=None):
    parser = argparse.ArgumentParser(add_help=False, allow_abbrev=False)
    parser.add_argument(MARKER_FLAG, action='store_true', required=True)
    parser.add_argument('--harness', choices=('claude', 'codex', 'agy'), required=True)
    parser.add_argument('--event', choices=('prompt', 'pre-tool'), required=True)
    try:
        args = parser.parse_args(argv)
        payload = json.load(getattr(sys.stdin, 'buffer', sys.stdin), parse_constant=_invalid_constant)
        result = handle_event(args.harness, args.event, payload)
    except (SystemExit, ValueError, OSError, RecursionError):
        result = {}
    print(json.dumps(result))
    return 0


if __name__ == '__main__':
    sys.exit(main())
