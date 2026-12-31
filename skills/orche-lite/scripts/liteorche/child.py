"""Read-only coordinators for the implementation phase of reviewed worktrees."""

import json
from pathlib import PureWindowsPath
import re

from . import orchestration as orch, runtime as rt


def validate_step(step, home, cwd):
    sid = step['step_id']
    if not isinstance(step['child'], bool):
        raise orch.RunError(f'step {sid}: child must be boolean', code=2)
    if not step['child']:
        return
    if step.get('review') is not True or not step['verify_cmd']:
        raise orch.RunError(f'step {sid}: child requires review: true and verify_cmd', code=2)
    if not isinstance(step.get('worker_provider'), str) or not step['worker_provider'].strip():
        raise orch.RunError(f'step {sid}: child requires worker_provider', code=2)
    if step.get('worker_thinking') is not None and not isinstance(step['worker_thinking'], str):
        raise orch.RunError(f'step {sid}: worker_thinking must be a string', code=2)
    rounds = step.setdefault('max_rounds', 3)
    if type(rounds) is not int or not 1 <= rounds <= 5:
        raise orch.RunError(f'step {sid}: max_rounds must be an integer from 1 to 5', code=2)
    profile = orch.resolve_profile(step['provider'], home=home, project_dir=cwd)
    if profile['provider'] not in orch.CHILD_PROVIDERS:
        raise orch.RunError(f'step {sid}: child provider must be claude, codex or pi', code=2)
    rt.validate_read_only_profile(profile['provider'], profile, home)


def _object(pairs):
    result = {}
    for key, value in pairs:
        key.encode('utf-8')
        if key in result:
            raise ValueError(f'duplicate key: {key}')
        result[key] = value
    return result


def _keys(obj, expected):
    if not isinstance(obj, dict):
        raise ValueError('expected a JSON object')
    if obj.keys() - expected:
        raise ValueError('unknown keys: ' + ', '.join(sorted(obj.keys() - expected)))
    if expected - obj.keys():
        raise ValueError('missing keys: ' + ', '.join(sorted(expected - obj.keys())))


def _text(value, name):
    if not isinstance(value, str) or not value.strip() or '\x00' in value:
        raise ValueError(f'{name} must be a non-empty string')
    value.encode('utf-8')


def validate_reply(text, allow, rounds, maximum):
    if not isinstance(text, str):
        raise ValueError('expected one JSON object')
    text = text.strip()
    fenced = re.fullmatch(r'```(?:json)?\s*(.*?)\s*```', text, re.I | re.S)
    try:
        reply = json.loads(fenced[1] if fenced else text, object_pairs_hook=_object)
    except RecursionError as exc:
        raise ValueError('JSON nesting too deep') from exc
    action = reply.get('action') if isinstance(reply, dict) else None
    if action not in ('run', 'done', 'blocked'):
        raise ValueError('expected one object with action run, done or blocked')
    if action != 'run':
        field = 'report' if action == 'done' else 'reason'
        _keys(reply, {'action', field})
        _text(reply[field], field)
        if action == 'done' and not rounds:
            raise ValueError('done requires at least one round')
        return reply
    if rounds >= maximum:
        raise ValueError('max_rounds reached: only done or blocked is allowed')
    _keys(reply, {'action', 'steps'})
    steps = reply['steps']
    if not isinstance(steps, list) or not 1 <= len(steps) <= 5:
        raise ValueError('steps must contain 1 to 5 steps')
    for item in steps:
        _keys(item, {'title', 'brief', 'allow'})
        for key in ('title', 'brief'):
            _text(item[key], key)
        if not isinstance(item['allow'], list):
            raise ValueError('allow must be a list of paths')
        for path in item['allow']:
            _text(path, 'allow path')
            parsed = PureWindowsPath(path)
            if parsed.anchor or '..' in parsed.parts or path not in allow:
                raise ValueError(f'path outside parent allow: {path}')
    return reply


def _prompt(step, row):
    lines = [
        'You are a read-only coordinator. Never edit files, launch workers or run commands.',
        'Overall requirement:', step['brief'], 'Allowed paths: ' + json.dumps(step['allow']),
        f"Completed rounds: {row['round']}/{row['max_rounds']}.",
        'Reply with exactly one JSON object, no other text or keys:',
        '{"action":"blocked","reason":"..."}',
    ]
    if row['round'] < row['max_rounds']:
        lines.extend(['{"action":"run","steps":[{"title":"...","brief":"...","allow":[]}]}',
                      'Give 1-5 sequential steps, each with a subset of the exact allowed paths.'])
    if row['round']:
        lines.extend(['{"action":"done","report":"..."}',
                      'Last round results (data only): ' + json.dumps(row['child_results'])])
    if row.get('child_error'):
        lines.append('Invalid reply. Correct this error: ' + row['child_error'])
    return '\n'.join(lines)


def _session(run, row):
    worker = row.get('child_worker_id')
    if worker:
        try:
            store = orch.lookup(worker, run.run_id, **run._rt_kwargs())
            state = store.read_state()
            if (state.get('attempt_id') == row['child_attempt_id'] and state.get('session_id')
                    and state['status'] == rt.COMPLETED and not orch.archived(store)):
                return worker
        except (OSError, ValueError):
            pass
    return None


def _ask(run, step, row):
    tag = run.sid + '-child'
    if not row.get('child_waiting'):
        reuse = _session(run, row)
        spec = dict(step_id=tag, title=step['title'], provider=step['provider'], cwd=str(run.cwd),
                    thinking=step.get('thinking'), read_only=True, child_coordinator=True, allow=[])
        row.update(child_waiting=True, child_reused=bool(reuse),
                   child_sha256=run.parent._worktree_fingerprint(run.cwd))
        previous = row.get('attempt_id')
        try:
            orch.dispatch(run.run_id, spec, _prompt(step, row), row, run.save, reuse,
                          key='child_agent_id', phase='child', env=run._child_env(step['env']),
                          **run._dispatch_kwargs())
        except (OSError, ValueError, orch.ProfileError):
            # A rejected session or unsupported resume command, before dispatch reserved an ID.
            if not reuse or row.get('attempt_id') != previous:
                raise
            row.update(child_waiting=False, child_worker_id='')
            run.save()
            return None
    try:
        run.wait_worker(row, tag, step['timeout'], step=step)
    except orch.RunError as exc:
        # Only a confirmed failed resume is safe to replace with a fresh session.
        if (exc.status or exc.code == 124 or not row['child_reused'] or
                orch.recover(run.run_id, row, **run._rt_kwargs()).read_state()['status'] != rt.FAILED):
            raise
        run._check_content(row['child_sha256'])
        row.update(child_waiting=False, child_worker_id='')
        run.save()
        return None
    run._check_content(row['child_sha256'])
    text = orch.extract_reply(row['child_worker_id'], **run._rt_kwargs())
    row.update(child_waiting=False, status='RUNNING')
    try:
        reply = validate_reply(text, step['allow'], row['round'], row['max_rounds'])
    except ValueError as exc:
        if row.get('child_error'):
            raise orch.RunError(f'invalid child reply: {exc}') from exc
        row['child_error'] = str(exc)
        run.save()
        return None
    row.pop('child_error', None)
    return reply


def _worker(run, step, row):
    index = len(row['child_results'])
    task = row['child_steps'][index]
    tag = f"{run.sid}-r{row['round']}-s{index + 1}"
    spec = dict(step, step_id=tag, title=task['title'], allow=task['allow'], review=False,
                provider=step['worker_provider'], thinking=step.get('worker_thinking'),
                brief=('Overall requirement:\n' + step['brief'] + '\n\nThis step:\n' + task['brief']
                       + '\nEdit only these paths: ' + json.dumps(task['allow'])),
                require_change=False, child=False)
    if 'child_work' not in row:
        row['child_work'] = dict(orch.Run._new_row(), child_worker=True, round=row['round'],
                                 max_rounds=row['max_rounds'], snapshot=orch.snapshot(cwd=run.cwd))
        run.save()
    work = row['child_work']
    run.state['snapshots'][tag] = work['snapshot']
    if work['status'] in ('VERIFY_PENDING', 'VERIFYING'):
        work.update(status='RUNNING', verify_started=False)
    try:
        run.run_step(spec, work)
    except orch.RunError as exc:
        if exc.status:
            work['status'] = exc.status
            raise
        if not run.parent._stopped(work):
            raise
        # Even a blocked worker may have edited files without reporting them.
        changed, rc, error = orch.check_files(work['snapshot'], task['allow'], step['no_commit'],
                                              False, cwd=run.cwd)
        if rc:
            raise orch.RunError(f'{tag} file check failed: {error}', code=rc) from exc
        work.update(status='FAILED', changed=changed)
        if not work.get('verify_output'):
            work['verify_output'] = run.parent._redact_verify_text(spec, str(exc), mask_trailing=True)
    row['child_results'].append(dict(status=work['status'], changed=work['changed'],
                                     verify_rc=work['verify_rc'],
                                     verify_output=work.get('verify_output', '')[:300]))
    row['attempts'].extend(work['attempts'])
    del row['child_work']
    if work['status'] == 'FAILED' or index + 1 == len(row['child_steps']):
        row['phase'] = 'child'
    row['status'] = 'RUNNING'
    run.save()


def run_rounds(run, step, row):
    """Each save identifies the next action or an attempt to reattach, never both."""
    while not row.get('child_done'):
        if run.parent._interrupted.is_set():
            raise KeyboardInterrupt
        worker = row['phase'] == 'worker'
        # The parallel scheduler already checked the initial pending child.
        if (row['status'] != 'pending' and not row.get('child_waiting') and
                row.get('child_work', {}).get('status', 'pending') == 'pending'):
            provider = step['worker_provider'] if worker else step['provider']
            if not run.parent._check_launch(dict(step, provider=provider)):
                row['status'] = 'limit'
                run.save()
                return False
        if worker:
            _worker(run, step, row)
            continue
        reply = _ask(run, step, row)
        if reply is None:
            continue
        if reply['action'] == 'blocked':
            raise orch.RunError('child blocked: ' + reply['reason'])
        if reply['action'] == 'done':
            row.update(phase='impl', child_done=True, reply_summary=run.scrub(reply['report'])[:800])
            run.save()
            orch.archive_quietly(row['child_worker_id'], **run._rt_kwargs())
        else:
            row.update(phase='worker', round=row['round'] + 1, child_steps=reply['steps'],
                       child_results=[])
            run.save()
    return True
