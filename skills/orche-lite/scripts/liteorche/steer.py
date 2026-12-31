"""Deliver a new user instruction to a running ``run`` implementation worker.

``steer`` never touches the run state. It files one request next to the worker
attempt; the process executing ``run`` claims it, the worker's supervisor stops
the CLI, and the owner resumes the same session. Every change of a request is a
compare-and-set under the worker's control lock::

    queued -> claimed -> interrupting -> delivered | rejected
"""

import hashlib
import json
from pathlib import Path
import re
import secrets
import tempfile
import time

from . import runtime as rt
from .platform_compat import acquire_lock, atomic_write_json, is_locked

OPEN = ('queued', 'claimed', 'interrupting')
STEERABLE_PHASES = ('impl', 'review', 'fix', 'rereview', 'child', 'worker')
REPLY_WAIT = 15
DETACHED_REPLY_WAIT = 2


class Refused(Exception):
    """The instruction was not delivered."""


def _path(store, attempt):
    return store.control_dir / rt._component(attempt) / 'steer.json'


def read(store, attempt):
    try:
        record = json.loads(_path(store, attempt).read_text(encoding='utf-8'))
    except (OSError, ValueError):
        return None
    return record if isinstance(record, dict) else None


def move(store, attempt, request_id, sources, **changes):
    """Change a request only while it is still in one of ``sources``."""
    with acquire_lock(store._control_lock, blocking=True):
        record = read(store, attempt)
        if (not record or record.get('request_id') != request_id
                or record.get('status') not in sources):
            return False
        atomic_write_json(_path(store, attempt), dict(record, **changes))
        return True


def _file(store, attempt, record):
    with acquire_lock(store._control_lock, blocking=True):
        previous = read(store, attempt)
        if previous and previous.get('status') in OPEN:
            raise Refused('An earlier instruction is still being delivered. '
                          'Wait a few seconds, then steer again.')
        atomic_write_json(_path(store, attempt), record)


def _safe_key(key):
    if re.fullmatch(r'[A-Za-z0-9_.-]{1,100}', key):
        return key
    return hashlib.sha256(key.encode()).hexdigest()


def _lock_path(key):
    return Path(tempfile.gettempdir()) / ('orche-lock-' + _safe_key(key) + '.lock')


def capabilities(state, home=None):
    """Capabilities of the worker's provider, or None when it cannot be resolved."""
    try:
        adapter = rt.make_adapter(state.get('provider'), home)
    except rt.ProfileError:
        return None
    return adapter.capabilities


def needs_followup(state, home=None):
    """True when the provider cannot be interrupted and resumed in place."""
    caps = capabilities(state, home)
    return caps is not None and not caps.supports_steer


def can_resume(state, home=None):
    """True when a finished worker can continue in the same session."""
    caps = capabilities(state, home)
    return bool(caps is not None and caps.supports_resume and state.get('session_id'))


def blocker(state, home=None, followup=False, replace=False):
    """Why this worker cannot be steered now, or ''."""
    status = state.get('status')
    if status in (rt.WAITING_PERMISSION, rt.WAITING_INPUT, rt.RETRY_WITH_APPROVAL):
        return ('The worker is waiting for approval. Answer it with approve, rerun the same '
                'run command, then steer.')
    if status == rt.COMPLETED:
        return ('The worker already finished; its work is being checked or reviewed. Let the '
                'run end, then give the instruction as a new step.')
    if status == rt.STARTING:
        return 'The worker is still starting. Steer again in a few seconds.'
    if status != rt.RUNNING:
        return 'The worker is not running (status %s).' % status
    provider = state.get('provider')
    caps = capabilities(state, home)
    if caps is None:
        return ('Provider %s cannot be steered. Let the run finish, or cancel the worker and '
                'start a new step with the new instruction.' % provider)
    if followup:
        if caps.supports_resume and not state.get('session_id'):
            return 'The worker has not reported a session yet. Steer again in a few seconds.'
        return ''
    if replace:
        return ''
    if not caps.supports_steer:
        return ('Provider %s cannot be steered. Let the run finish, or cancel the worker and '
                'start a new step with the new instruction.' % provider)
    if not state.get('session_id'):
        return 'The worker has not reported a session yet. Steer again in a few seconds.'
    return ''


def _detached(state_path):
    from . import detach
    record = detach._read_json(detach.record_path(state_path))
    return bool(record) and record.get('status') == 'running'


def _load_run(state_path):
    try:
        state = json.loads(state_path.read_text(encoding='utf-8'))
    except FileNotFoundError:
        raise ValueError('State file not found: %s' % state_path)
    if not isinstance(state, dict) or not isinstance(state.get('steps'), dict):
        raise ValueError('Not a run state file: %s' % state_path)
    if 'worktrees' in state:
        return state, True
    if 'review_snapshots' not in state:
        raise Refused('Only a run or run-parallel state can be steered, not run-batch. Let it '
                      'finish, or cancel the worker and start a new step with the instruction.')
    return state, False


def _target(state, step_id):
    """The single implementation step that is running."""
    rows = state['steps']
    if step_id:
        if step_id not in rows:
            raise ValueError('Unknown step: ' + step_id)
        found = [step_id]
    else:
        found = [sid for sid, row in rows.items()
                 if row.get('status') in ('launching', 'RUNNING', 'NEEDS_INPUT')]
    row = rows[found[0]] if len(found) == 1 else {}
    if row.get('status') not in ('launching', 'RUNNING', 'NEEDS_INPUT'):
        raise Refused('No step is running: the run is between steps, at a checkpoint or over. '
                      'Put the instruction into a new step.')
    if row.get('phase', 'impl') not in STEERABLE_PHASES:
        raise Refused('Step %s is in its %s phase; only implementation, fix, review and child '
                      'workers can be steered. Let it finish, then put the instruction into a '
                      'new step.' % (found[0], row.get('phase')))
    return found[0], row


def _parallel_targets(state, step_id):
    """The running implementation workers to steer, one or all."""
    rows = state['steps']
    live = ('launching', 'RUNNING', 'NEEDS_INPUT')
    if step_id:
        if step_id not in rows:
            raise ValueError('Unknown step: ' + step_id)
        found = [step_id]
    else:
        found = [sid for sid, row in rows.items() if row.get('status') in live]
        if not found:
            raise Refused('No step is running: the run is between steps, at a checkpoint or '
                          'over. Put the instruction into a new step.')
    targets = []
    for sid in found:
        row = rows[sid]
        if row.get('status') not in live:
            if step_id:
                raise Refused('No step is running: the run is between steps, at a checkpoint '
                              'or over. Put the instruction into a new step.')
            continue
        phase = row.get('phase', 'impl')
        if phase not in STEERABLE_PHASES:
            if step_id:
                raise Refused('Step %s is in its %s phase; only implementation, fix, review and '
                              'child workers can be steered. Let it finish, then put the '
                              'instruction into a new step.' % (sid, phase))
            continue
        targets.append((sid, row))
    if not targets:
        raise Refused('No implementation, fix, review or child worker is running; let the '
                      'current work finish, then put the instruction into a new step.')
    return targets


def _state_kind(state):
    if 'worktrees' in state:
        return 'parallel'
    if 'review_snapshots' in state:
        return 'run'
    if 'spec_sha256' in state or 'batch_index' in state:
        return 'batch'
    return None


def _batch_targets(state, step_id):
    """The running batch workers to steer, one or all. They continue after finishing."""
    rows = state['steps']
    live = ('launching', 'RUNNING', 'NEEDS_INPUT')
    if step_id:
        if step_id not in rows:
            raise ValueError('Unknown step: ' + step_id)
        found = [step_id]
    else:
        found = [sid for sid, row in rows.items() if row.get('status') in live]
        if not found:
            raise Refused('No step is running: the batch is between steps or over. '
                          'Put the instruction into a new step.')
    targets = []
    for sid in found:
        row = rows[sid]
        if row.get('status') not in live:
            if step_id:
                raise Refused('No step is running: the batch is between steps or over. '
                              'Put the instruction into a new step.')
            continue
        targets.append((sid, row))
    if not targets:
        raise Refused('No step is running: the batch is between steps or over. '
                      'Put the instruction into a new step.')
    return targets


def _target_worker(kind, row):
    if kind == 'batch':
        return row.get('worker_id') or row.get('agent_id')
    phase = row.get('phase', 'impl')
    if phase == 'child':
        return row.get('child_worker_id') or row.get('worker_id')
    if phase == 'worker':
        return (row.get('child_work') or {}).get('worker_id')
    return row.get(phase + '_worker_id')


def claim_followup(store, attempt):
    """Take a queued follow-up request for a finished worker, or return None."""
    record = read(store, attempt)
    if (not record or record.get('status') != 'queued'
            or record.get('mode') != 'followup'):
        return None
    if move(store, attempt, record['request_id'], ('queued',), status='claimed'):
        return record
    return None


def deliver_followup(store, record, new_attempt_id=None):
    return move(store, record['attempt_id'], record['request_id'], OPEN,
                status='delivered', new_attempt_id=new_attempt_id)


def refuse_followup(store, record, reason):
    return move(store, record['attempt_id'], record['request_id'], OPEN,
                status='rejected', reason=reason)


def refuse_queued(store, attempt, reason):
    record = read(store, attempt) if attempt else None
    if record and record.get('status') == 'queued':
        refuse_followup(store, record, reason)


def _worker_target(target, run_id, home, env):
    """Find the worker for a worker ID or a worker state.json path."""
    raw = str(target)
    path = Path(target)
    resolved = path.resolve()
    if resolved.is_file():
        try:
            data = json.loads(resolved.read_text(encoding='utf-8'))
        except (OSError, ValueError):
            data = None
        if isinstance(data, dict) and data.get('worker_id') and data.get('run_id'):
            worker = data['worker_id']
            run_id = data['run_id']
            store = rt.WorkerStore(None, run_id, worker, home=home, env=env)
            return store, run_id, worker
        return None
    if re.fullmatch(r'[A-Za-z0-9_-][A-Za-z0-9_.-]*', raw):
        from . import orchestration as orch
        try:
            store = orch.lookup(raw, run_id, home=home, env=env)
        except (ValueError, OSError) as exc:
            raise Refused(str(exc))
        return store, store.run_id, raw
    return None


def _wait_request(run, item, home, env, owner, gone, deadline, followup=False,
                  replace=False):
    store = rt.WorkerStore(None, run['run_id'], item['worker_id'], home=home, env=env)
    attempt, request_id = item['attempt_id'], item['request_id']
    while True:
        record = read(store, attempt)  # None: a momentary read failure
        if record and record.get('request_id') != request_id:
            raise Refused('The request was replaced before delivery was confirmed.')
        record = record or {'status': None}
        public = {key: value for key, value in item.items()
                  if key not in ('followup', 'replace')}
        if record['status'] == 'delivered':
            return dict(public, delivery='delivered',
                        new_attempt_id=record.get('new_attempt_id'))
        if record['status'] == 'rejected':
            raise Refused(record.get('reason') or 'The run rejected the instruction.')
        if record['status'] == 'queued':
            if not is_locked(owner):
                reason = gone
            elif followup:
                reason = ''
            else:
                reason = blocker(store.read_state(), store.root, replace=replace)
            if reason and move(store, attempt, request_id, ('queued',),
                               status='rejected', reason=reason):
                raise Refused(reason)
        if time.monotonic() >= deadline:
            return dict(public, delivery='queued')
        time.sleep(.1)


def request_steer(state_path, message, step_id=None, *, home=None, env=None,
                  wait=None, run_id=None, replace=False):
    if not isinstance(message, str) or not message.strip():
        raise ValueError('The instruction is empty')
    raw = str(state_path)
    path = Path(state_path)
    resolved = path.resolve()
    run = None
    worker_target = None
    kind = None
    if resolved.is_file():
        try:
            data = json.loads(resolved.read_text(encoding='utf-8'))
        except (OSError, ValueError):
            raise ValueError('Not a run state file: %s' % resolved)
        if not isinstance(data, dict):
            raise ValueError('Not a run state file: %s' % resolved)
        if isinstance(data.get('steps'), dict):
            kind = _state_kind(data)
            if kind is None:
                raise Refused('Only a run, run-parallel or run-batch state can be steered.')
            run = data
        elif data.get('worker_id') and data.get('run_id'):
            worker_target = resolved
        else:
            raise ValueError('Not a run state file: %s' % resolved)
    else:
        worker_target = raw
    if wait is None:  # a background run reports the outcome through status
        wait = DETACHED_REPLY_WAIT if resolved.is_file() and _detached(resolved) else REPLY_WAIT
    if worker_target is not None:
        found = _worker_target(worker_target, run_id, home, env)
        if found is None:
            if not path.exists():
                raise ValueError('State file not found: %s' % resolved)
            raise ValueError('Not a run state file: %s' % resolved)
        store, run_id_value, worker = found
        state = store.read_state()
        if step_id and step_id != worker:
            raise ValueError('Unknown step: ' + step_id)
        sid = worker
        targets = [(sid, state)]
        kind = 'worker'
        followup = True
        owner = _lock_path('steer-owner-' + run_id_value)
        run = {'run_id': run_id_value}
    else:
        followup = kind == 'batch'
        if kind == 'batch':
            targets = _batch_targets(run, step_id)
            owner_key = 'batch-' + hashlib.sha256(str(resolved).encode()).hexdigest()
        elif kind == 'parallel':
            targets = _parallel_targets(run, step_id)
            owner_key = 'run-parallel-' + hashlib.sha256(str(resolved).encode()).hexdigest()
        else:
            targets = [_target(run, step_id)]
            owner_key = 'run-' + hashlib.sha256(str(resolved).encode()).hexdigest()
        owner = _lock_path(owner_key)
    gone = ('No run process is waiting on this state. Rerun the same run command, then '
            'steer again.')
    if followup and kind == 'worker':
        gone = ('No command is waiting on this worker. Run it again, then steer again.')
    prepared = []
    for sid, row in targets:
        if kind == 'worker':
            store = rt.WorkerStore(None, run['run_id'], sid, home=home, env=env)
            state = row
        else:
            worker = _target_worker(kind, row)
            if not worker:
                raise Refused('The worker is still starting. Steer again in a few seconds.')
            store = rt.WorkerStore(None, run['run_id'], worker, home=home, env=env)
            state = store.read_state()
        attempt = state.get('attempt_id')
        if not attempt:
            raise Refused('The worker is still starting. Steer again in a few seconds.')
        previous = read(store, attempt)
        if previous and previous.get('status') in OPEN:
            raise Refused('An earlier instruction is still being delivered. '
                          'Wait a few seconds, then steer again.')
        item_followup = followup
        item_replace = False
        if not item_followup:
            if replace:
                item_replace = True
            elif needs_followup(state, store.root):
                # No in-place steering: queue a follow-up for when this worker finishes.
                item_followup = True
        reason = blocker(state, store.root, followup=item_followup,
                         replace=item_replace)
        if reason:
            raise Refused(reason)
        prepared.append((sid, store, attempt, item_followup, item_replace))
    if not is_locked(owner):
        raise Refused(gone)
    requests = []
    for sid, store, attempt, item_followup, item_replace in prepared:
        request_id = secrets.token_hex(12)
        record = dict(
            request_id=request_id, run_id=run['run_id'], step_id=sid,
            worker_id=store.worker_id, attempt_id=attempt, message=message.strip(),
            status='queued', reason='')
        if item_followup:
            record['mode'] = 'followup'
        if item_replace:
            record['replace'] = True
        _file(store, attempt, record)
        requests.append(dict(run_id=run['run_id'], step_id=sid, worker_id=store.worker_id,
                             attempt_id=attempt, request_id=request_id,
                             followup=item_followup, replace=item_replace))
    deadline = time.monotonic() + wait
    results = [_wait_request(run, item, home, env, owner, gone, deadline,
                             followup=item['followup'], replace=item['replace'])
               for item in requests]
    if len(results) == 1:
        return results[0]
    return dict(run_id=run['run_id'],
                delivery=('delivered' if all(item['delivery'] == 'delivered'
                                             for item in results) else 'queued'),
                deliveries=results)
