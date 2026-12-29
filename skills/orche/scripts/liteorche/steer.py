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
import secrets
import tempfile
import time

from . import runtime as rt
from .platform_compat import acquire_lock, atomic_write_json, is_locked

OPEN = ('queued', 'claimed', 'interrupting')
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


def blocker(state, home=None):
    """Why this worker cannot be interrupted and resumed now, or ''."""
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
    try:
        adapter = rt.make_adapter(provider, home)
    except rt.ProfileError:
        adapter = None
    if adapter is None or not adapter.capabilities.supports_steer:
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
    if 'review_snapshots' not in state:
        raise Refused('Only a run state can be steered, not run-batch or run-parallel. Let it '
                      'finish, or cancel the worker and start a new step with the instruction.')
    return state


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
    if row.get('phase') != 'impl':
        raise Refused('Step %s is in its %s phase; only implementation can be steered. Let it '
                      'finish, then put the instruction into a new step.'
                      % (found[0], row.get('phase')))
    return found[0], row


def request_steer(state_path, message, step_id=None, *, home=None, env=None,
                  wait=None):
    if not isinstance(message, str) or not message.strip():
        raise ValueError('The instruction is empty')
    state_path = Path(state_path).resolve()
    if wait is None:  # a background run reports the outcome through status
        wait = DETACHED_REPLY_WAIT if _detached(state_path) else REPLY_WAIT
    run = _load_run(state_path)
    sid, row = _target(run, step_id)
    worker = row.get('impl_worker_id')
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
    reason = blocker(state, store.root)
    if reason:
        raise Refused(reason)
    # The lock cmd run holds for as long as a process is executing this state.
    key = 'run-' + hashlib.sha256(str(state_path).encode()).hexdigest()
    owner = Path(tempfile.gettempdir()) / ('orche-lock-' + key + '.lock')
    gone = ('No run process is waiting on this state. Rerun the same run command, then '
            'steer again.')
    if not is_locked(owner):
        raise Refused(gone)
    request_id = secrets.token_hex(12)
    _file(store, attempt, dict(
        request_id=request_id, run_id=run['run_id'], step_id=sid, worker_id=worker,
        attempt_id=attempt, message=message.strip(), status='queued', reason=''))
    result = dict(run_id=run['run_id'], step_id=sid, worker_id=worker,
                  attempt_id=attempt, request_id=request_id)
    deadline = time.monotonic() + wait
    while True:
        record = read(store, attempt)  # None: a momentary read failure
        if record and record.get('request_id') != request_id:
            raise Refused('The request was replaced before delivery was confirmed.')
        record = record or {'status': None}
        if record['status'] == 'delivered':
            return dict(result, delivery='delivered',
                        new_attempt_id=record.get('new_attempt_id'))
        if record['status'] == 'rejected':
            raise Refused(record.get('reason') or 'The run rejected the instruction.')
        if record['status'] == 'queued':
            latest = store.read_state()
            reason = gone if not is_locked(owner) else blocker(latest)
            if reason and move(store, attempt, request_id, ('queued',),
                               status='rejected', reason=reason):
                raise Refused(reason)
        if time.monotonic() >= deadline:
            return dict(result, delivery='queued')
        time.sleep(.1)
