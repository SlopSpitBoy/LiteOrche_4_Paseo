"""Run ``run``, ``run-parallel`` or ``run-batch`` in the background and report on it.

``--detach`` validates in the caller, then starts this file as a detached child that
calls the unchanged command. The child owns one lock per state path for as long as
it runs, and keeps a private record and log next to the state file. ``status`` only
reads them.
"""

import argparse
from contextlib import contextmanager
import datetime
import hashlib
import json
import math
import re
import os
from pathlib import Path
import secrets
import shlex
import subprocess
import sys
import tempfile
import time
import traceback
from types import SimpleNamespace

if __name__ == '__main__':  # started by path, like the worker supervisor
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from liteorche import api, bug_report, orchestration as engine, runtime as rt, steer, wake  # noqa: E402
from liteorche import watch as worker_watch  # noqa: E402
from liteorche.git_checks import git, git_root, in_git_repo  # noqa: E402
from liteorche.platform_compat import (  # noqa: E402
    acquire_lock, atomic_write_json, detached_popen, is_locked, terminate_process_tree)

COMMANDS = ('run', 'run-parallel', 'run-batch')
WAIT_CAP = 1200
READY_TIMEOUT = 30
WOKE = 'answer any new user message first, then run the same command again in this turn.'
DUPLICATE_EXIT = 75
LIVE_STEPS = ('launching', 'RUNNING', 'NEEDS_INPUT', 'checking', 'VERIFYING', 'VERIFY_PENDING')
ARGUMENTS = ('plan', 'spec', 'state', 'run_id', 'notify_agent', 'max_parallel', 'timeout', 'max_usage')
PATHS = ('plan', 'spec', 'state')
RECENT_LIMIT = 10


def record_path(state):
    return state.with_name(state.name + '.detach.json')


def _temp_lock(prefix, state):
    digest = hashlib.sha256(str(state).encode()).hexdigest()
    return Path(tempfile.gettempdir()) / ('orche-' + prefix + digest + '.lock')


@contextmanager
def _gate(state):
    """Held only while the owner lock is touched, so a probe never looks like a run."""
    with acquire_lock(_temp_lock('owner-gate-', state), blocking=True):
        yield


def _take_ownership(state):
    """The one owner lock of a state path, or None at once if a run holds it."""
    with _gate(state):
        try:
            return acquire_lock(_temp_lock('owner-', state))
        except BlockingIOError:
            return None


def _owner_held(state):
    with _gate(state):
        return is_locked(_temp_lock('owner-', state))


def _busy(command, state):
    """Held by a detached or foreground run, or by a Python API run."""
    return _owner_held(state) or _busy_inner(command, state)


def _busy_inner(command, state):
    """The command's own lock, which Python API runs also hold."""
    prefix = {'run': 'lock-run-', 'run-batch': 'lock-batch-',
              'run-parallel': 'lock-run-parallel-'}[command]
    return is_locked(_temp_lock(prefix, state))


def command_line(*args):
    """A command that works for this installation."""
    helper = Path(__file__).resolve().parents[1] / 'orche_helper.py'
    name = Path(sys.argv[0]).stem
    if name == 'orche':
        parts = ['orche']
    elif helper.is_file() and name != 'liteorche':
        parts = ['python' if os.name == 'nt' else 'python3', str(helper)]
    else:
        parts = ['liteorche']
    parts.extend(str(item) for item in args)
    if os.name == 'nt':
        return subprocess.list2cmdline(parts)
    return ' '.join(shlex.quote(item) for item in parts)


def status_command(state, request_id=None):
    args = ['status', '--state', state, '--wait', WAIT_CAP]
    if request_id:
        args += ['--request', request_id]
    return command_line(*args)


def _already_running(state):
    return api.LiteOrcheError(
        'This state is already running; nothing was started. Check it with: '
        + status_command(state), code='already_running', exit_code=2)


def owned(func):
    """Wrap a foreground command so no second run can start on the same state."""
    if func is None:
        return None

    def call(args):
        state = Path(args.state).resolve()
        handle = _take_ownership(state)
        if handle is None:
            raise _already_running(state)
        with handle:
            # An older detached result must not be reported for this run, but it
            # stays if nothing ran (bad arguments, a changed plan).
            record, before = _read_json(record_path(state)), _read_bytes(state)
            if record is not None:
                _remove(record_path(state))
            try:
                return func(args)
            finally:
                if record is not None and _read_bytes(state) == before:
                    atomic_write_json(record_path(state), record)
    return call


def _remove(path):
    for attempt in range(6):
        try:
            return path.unlink()
        except FileNotFoundError:
            return
        except PermissionError:  # Windows: a ``status`` poll has it open
            if os.name != 'nt' or attempt == 5:
                raise
            time.sleep(.05)


def _read_bytes(path):
    try:
        return path.read_bytes()
    except OSError:
        return None


def _read_json(path):
    """The object in a file, or None if absent or momentarily unreadable."""
    for attempt in range(3):
        try:
            value = json.loads(path.read_text(encoding='utf-8'))
            return value if isinstance(value, dict) else None
        except FileNotFoundError:
            return None
        except (OSError, ValueError):
            time.sleep(.02 * (attempt + 1))
    return None


def _recent_file():
    return rt.runtime_root() / 'recent_states.json'


def recent_states():
    """Read the most recently started detached states, newest first."""
    try:
        values = json.loads(_recent_file().read_text(encoding='utf-8'))
    except (OSError, ValueError):
        return []
    if not isinstance(values, list):
        return []
    return list(dict.fromkeys(Path(value) for value in values
                              if isinstance(value, str) and Path(value).is_absolute()))[:RECENT_LIMIT]


def _remember_state(state):
    try:
        path = _recent_file()
        with acquire_lock(path.with_suffix('.lock'), blocking=True):
            states = [state] + [old for old in recent_states() if old != state]
            atomic_write_json(path, [str(item) for item in states[:RECENT_LIMIT]])
    except OSError:
        pass  # The run is already started; an unavailable index is not fatal.


# Starting

def _validate(args, state):
    """Report plan and argument errors the way the foreground command does."""
    try:
        if not state.parent.is_dir():
            raise ValueError('The folder of --state does not exist: %s' % state.parent)
        if args.cmd == 'run':
            folders = [engine.Run(args.plan, state, args.run_id).cwd]
        elif args.cmd == 'run-parallel':
            folders = [engine.ParallelRun(args.plan, state, args.run_id, args.max_parallel,
                                          args.timeout).cwd]
        else:
            batch = engine.Batch(args)
            for spec in batch.config.values():
                spec['brief_file'].read_text(encoding='utf-8')
            folders = list(batch.groups)
        _check_location(state, folders)
    except Exception as exc:
        raise api._api_error(exc) from exc


def _check_location(state, folders):
    """The record and log must not show up in a step's changed-file check."""
    target = Path(os.path.realpath(state.parent)) / state.name
    for folder in folders:
        if not in_git_repo(cwd=folder):
            continue
        root = Path(git_root(cwd=folder))
        if root not in target.parents:
            continue
        for name in ('.detach.json', '.detach-00000000.log'):
            path = str(target) + name
            if git('check-ignore', '-q', path, check=False, cwd=root).returncode:
                raise ValueError(
                    '--detach keeps a status record and a log next to the state file, and the '
                    'file check would count them as changes. Put --state outside the work tree '
                    'or in an ignored folder.')


def start(args):
    """Start the command in the background and return once it owns the state."""
    state = Path(args.state).resolve()
    if _busy(args.cmd, state):
        raise _already_running(state)
    _validate(args, state)
    launch = secrets.token_hex(12)
    log = state.with_name(state.name + '.detach-' + launch[:8] + '.log')
    values = {}
    for name in ARGUMENTS:
        value = getattr(args, name, None)
        values[name] = str(Path(value).resolve()) if name in PATHS and value else value
    job = json.dumps(dict(command=args.cmd, launch_id=launch, log=str(log), args=values))
    descriptor = os.open(log, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        proc = detached_popen([sys.executable, str(Path(__file__).resolve()), job],
                              no_window=True, stdin=subprocess.DEVNULL,
                              stdout=descriptor, stderr=descriptor)
    finally:
        os.close(descriptor)
    deadline = time.monotonic() + READY_TIMEOUT
    while True:
        exited = proc.poll()  # before the read, so a fast finish is not missed
        record = _read_json(record_path(state))
        if record and record.get('launch_id') == launch:
            break
        if exited is None and time.monotonic() < deadline:
            time.sleep(.05)
            continue
        if exited is None:
            terminate_process_tree(proc.pid)
            proc.wait(timeout=10)
        output = log.read_text(encoding='utf-8', errors='replace').strip()
        try:
            log.unlink()
        except OSError:
            pass
        if exited == DUPLICATE_EXIT:
            raise _already_running(state)
        raise api.LiteOrcheError(
            'The background run did not start.' + (' ' + output[-1500:] if output else ''),
            code='detach_failed', exit_code=1)
    _remember_state(state)
    return dict(detached=True, status='running', state_path=str(state), log=str(log),
                status_command=status_command(state))


STEER_NOTICE_KO = (
    '작업 도중에 관제탑에게 명령을 내리시려면, 사용 중인 앱이 실행 중 입력을 지원하면 '
    '바로 메시지를 보내시고, 지원하지 않으면 중지 버튼을 누른 뒤 보내시면 됩니다.\n\n'
    '오케스트레이션은 백그라운드에서 실행되기 때문에 관제탑을 중단시켜도 진행 중인 작업은 '
    '멈추지 않으니 전혀 상관없습니다.'
)
STEER_NOTICE_EN = (
    'To give the coordinator instructions mid-run, just send a message if your app supports '
    'live input—otherwise press Stop and send your prompt.\n\n'
    'Orchestration runs in the background, so stopping the coordinator will not stop your '
    'running workers at all.'
)


def cmd_detach(args):
    result = start(args)
    print('STARTED: %s is running in the background' % args.cmd)
    print('STATE:', result['state_path'])
    print('LOG:', result['log'])
    print('CHECK:', result['status_command'])
    print('NOTICE: (ko) ' + STEER_NOTICE_KO)
    print('NOTICE: (en) ' + STEER_NOTICE_EN)


def json_detach(args):
    return 0, start(args), None


# The background child

def _outcome(state, code):
    """Status from the exit code and step rows of the command that just ran."""
    data = _read_json(state)
    if code == 0:
        if not isinstance(data, dict):
            return 'failed'
        reason = data.get('stop_reason')
        return reason if reason in ('checkpoint', 'limit') else 'completed'
    # A parallel run may also have a failed or timed-out worker while draining.
    if (code in (1, 124) and isinstance(data, dict) and 'worktrees' in data
            and data.get('stop_reason') == 'limit'):
        return 'limit'
    if code == 124:
        return 'timeout'
    data = data or {}
    rows = data.get('steps') if isinstance(data.get('steps'), dict) else {}
    if any(row.get('status') == 'NEEDS_INPUT' for row in rows.values()):
        return 'needs_input'
    return 'failed'


def child(argv):
    job = json.loads(argv[0])
    for stream in (sys.stdout, sys.stderr):
        stream.reconfigure(encoding='utf-8', errors='replace', line_buffering=True)
    command = job['command']
    values = job['args']
    for name in PATHS:
        if values.get(name):
            values[name] = Path(values[name])
    args = argparse.Namespace(cmd=command, dry_run=False, **values)
    state = args.state
    handle = _take_ownership(state)
    if handle is None or _busy_inner(command, state):
        return DUPLICATE_EXIT
    with handle:
        record = dict(launch_id=job['launch_id'], command=command, pid=os.getpid(),
                      started_at=time.time(), log=job['log'], status='running',
                      plan=str(values['plan']) if values.get('plan') else '')
        old = _read_json(record_path(state))
        if old:  # a waiting ``status`` must still learn how that run ended
            record['previous'] = dict(
                status='interrupted' if old.get('status') == 'running' else old.get('status'),
                exit_code=old.get('exit_code'))
        atomic_write_json(record_path(state), record)
        func = {'run': engine.cmd_run, 'run-parallel': engine.cmd_run_parallel,
                'run-batch': engine.cmd_run_batch}[command]
        try:
            code = func(args) or 0
        except BaseException as exc:
            if isinstance(exc, SystemExit):
                code = exc.code if isinstance(exc.code, int) else int(exc.code is not None)
            else:
                traceback.print_exc()
                code = 1
            report_id = bug_report.record(exc, args)
            if report_id:
                record['report_id'] = report_id
        sys.stdout.flush()
        atomic_write_json(record_path(state), dict(
            record, status=_outcome(state, code), exit_code=code, finished_at=time.time()))
    return code


# Status

def _workers_dir(run_id):
    return rt.runtime_root() / 'runs' / rt._component(run_id) / 'workers'


def _steers(run_id, rows):
    """Every filed ``steer`` request of the run's steerable workers."""
    found = []
    seen = set()
    for row in rows.values():
        workers = [row.get(phase + '_worker_id') for phase in steer.STEERABLE_PHASES]
        workers.extend([row.get('worker_id'), row.get('agent_id')])
        for worker in workers:
            if not worker or worker in seen:
                continue
            seen.add(worker)
            control = _workers_dir(run_id) / rt._component(worker) / 'control'
            for path in control.glob('*/steer.json'):
                item = _read_json(path)
                if not item or item.get('run_id') != run_id:
                    continue
                raw = item.get('status')
                shown = ('queued' if raw in steer.OPEN else
                         'refused' if raw == 'rejected' else raw)
                found.append(dict(request_id=item.get('request_id'), step_id=item.get('step_id'),
                                  status=shown, reason=item.get('reason') or ''))
    return found


def _approvals(run_id, rows, redact):
    found = []
    for sid, row in rows.items():
        worker = row.get('worker_id') or row.get('agent_id')
        if row.get('status') != 'NEEDS_INPUT' or not worker:
            continue
        item = dict(step_id=sid, worker_id=worker, pending=None)
        try:
            # Not api.inspect: that marks a crashed worker and stops its processes.
            store = engine.lookup(worker, run_id)
            seen = api._describe(worker, store, store.read_state(), strict=False)
            if redact:
                seen = api._redact_inspection(seen, api._worker_secrets(store))
            item['pending'] = seen['pending']
        except (api.LiteOrcheError, OSError, ValueError, KeyError) as exc:
            item['error'] = 'Cannot read the request: %s' % exc
        found.append(item)
    return found


def snapshot(state, redact=False):
    """One read-only look at a run. ``redact`` hides secrets, as ``--json`` does."""
    record = _read_json(record_path(state))
    if record and record.get('status') == 'running' and not _owner_held(state):
        latest = _read_json(record_path(state))  # it may have just finished
        if (latest and latest.get('launch_id') == record.get('launch_id')
                and latest.get('status') == 'running'):
            record = dict(latest, status='interrupted')
        else:
            record = latest
    data = _read_json(state) or {}
    rows = data.get('steps') if isinstance(data.get('steps'), dict) else {}
    if record is None and data.get('stop_reason') == 'limit' and not _owner_held(state):
        record = dict(status='limit')
    if record is None and any(row.get('max_rounds') and row.get('status') == 'NEEDS_INPUT'
                              for row in rows.values()) and not _owner_held(state):
        record = dict(status='needs_input')
    if record is None:
        if not _owner_held(state):
            raise ValueError('No background or running run is recorded for this state: %s'
                             % state)
        record = dict(status='running')  # a foreground run
    run_id = data.get('run_id') or ''
    status = record['status']
    if status == 'completed' and data.get('stop_reason') == 'limit':
        status = 'limit'
    running = status == 'running'
    approvals, steers = [], []
    if run_id:
        approvals = _approvals(run_id, rows, redact)
        steers = _steers(run_id, rows)
    if running and any(item['pending'] for item in approvals):
        status = 'needs_input'  # other parallel steps may still be working
    # A saved step error cuts a long request short; the structured one replaces it.
    asking = {item['step_id'] for item in approvals if item['pending']}
    steps = [dict(step_id=sid, status=row.get('status'), phase=row.get('phase'),
                  error='' if sid in asking else row.get('error') or '')
             for sid, row in rows.items()]
    for step in steps:
        row = rows[step['step_id']]
        if row.get('max_rounds'):
            step.update(round=row['round'], max_rounds=row['max_rounds'])
        if row.get('review_required'):
            step['review_status'] = row.get('review_status') or ''
    started = record.get('started_at')
    end = record.get('finished_at') or (time.time() if running else None)
    result = dict(
        status=status, running=running, command=record.get('command'), state_path=str(state),
        run_id=run_id, log=record.get('log'),
        elapsed_sec=int(end - started) if started and end else None,
        exit_code=record.get('exit_code'),
        launch_id=record.get('launch_id'), previous=record.get('previous'),
        current=[step['step_id'] for step in steps if step['status'] in LIVE_STEPS],
        steps=steps, approvals=approvals, steer=steers, error='')
    if status in ('failed', 'timeout', 'interrupted') and record.get('log'):
        try:
            tail = Path(record['log']).read_text(encoding='utf-8', errors='replace')
        except OSError:
            tail = ''
        if redact:  # before the cut, so a secret cannot straddle it
            tail = _redacted(dict(run_id=run_id, error=tail), record.get('plan'), rows)['error']
        result['error'] = tail.strip()[-600:]
    if status == 'needs_input':
        result['next'] = ('Answer with approve, then check status again.' if running else
                          'Answer with approve, then rerun the same command and state.')
    elif status == 'limit':
        result['error'] = data.get('limit_reason') or ''
        result['next'] = ('Answer with approve, then rerun the same command and state when the limit clears.'
                          if asking else 'Rerun the same command and state when the limit clears.')
    elif status == 'interrupted':
        result['next'] = 'Inspect the files, then rerun the same command and state.'
    if redact:
        result = _redacted(result, record.get('plan'), rows)
    elif isinstance(record.get('report_id'), str) and bug_report.ID.fullmatch(record['report_id']):
        result['report_id'] = record['report_id']
    return result


def _redacted(result, plan, rows):
    steps = (_read_json(Path(plan)) or {}).get('steps') if plan else None
    envs = [step.get('env') for step in steps or [] if isinstance(step, dict)]
    workers = {value for row in rows.values() for value in api._row_workers(row)}
    if result['run_id']:
        envs.extend(api._worker_envs(SimpleNamespace(run_id=result['run_id']), workers))
    return api._redact_result(result, api._secrets(os.environ, *envs))


def _marks(result):
    """What changes only when the coordinator has something to do."""
    failed = {step['step_id'] for step in result['steps'] if step['status'] == 'FAILED'}
    resolved = {item['request_id'] for item in result['steer'] if item['status'] != 'queued'}
    return failed, resolved


def watch(state, wait=0, request_id=None, redact=False, wakeable=False):
    """A snapshot, after at most ``wait`` seconds or as soon as it matters."""
    if not math.isfinite(wait) or wait < 0:
        raise ValueError('--wait must be zero or a positive number of seconds')
    deadline = time.monotonic() + min(wait, wake.CAP if wakeable else WAIT_CAP)
    state = Path(state).resolve()
    result = snapshot(state, redact)
    if request_id:
        known = {item['request_id'] for item in result['steer']}
        if request_id not in known:
            raise ValueError('Unknown steer request: ' + request_id)
    failed, resolved = _marks(result)
    launch = result['launch_id']
    detector = woke = None
    early = False
    check_pi = wakeable and wait > 0
    while result['status'] == 'running' and result['launch_id'] == launch:
        if request_id and any(item['request_id'] == request_id and item['status'] != 'queued'
                              for item in result['steer']):
            break
        now_failed, now_resolved = _marks(result)
        if now_failed - failed or now_resolved - resolved:
            break
        # Only reached while the job has nothing to report, so its state always wins.
        if check_pi:
            pending = wake.pi_pending()
            if pending is None:
                check_pi = False
                detector = wake.Detector()
            elif pending:
                early = True
                break
        if woke == 'input' and detector.spend():
            early = True
            break
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break
        pause = detector.pause if detector else time.sleep
        woke = pause(min(.2 if check_pi else .5, remaining))
        result = snapshot(state, redact)
    if wait and result['running'] and (result['status'] == 'needs_input'
                                       or _marks(result)[0] - failed):
        time.sleep(.5)  # the run may be ending on this change
        result = snapshot(state, redact)
    if wakeable:
        result['wake'] = ('early' if early else
                          'unavailable' if detector and detector.failed else None)
        if early:
            result['next'] = WOKE
    return result


SCRIPT_OUTPUT = re.compile(r'(verify_cmd failed \(rc -?\d+\)|Setup failed \(-?\d+\)):.*', re.DOTALL)


def format_status(result):
    head = ['STATUS: ' + result['status']]
    if result['command']:
        head.append('command: ' + result['command'])
    if result['elapsed_sec'] is not None:
        head.append('elapsed: %ss' % result['elapsed_sec'])
    if result['status'] == 'needs_input' and result['running']:
        head.append('still running')
    lines = [' | '.join(head)]
    previous = result['previous']
    if previous:
        code = previous['exit_code']
        lines.append('PREVIOUS run of this state: %s%s' % (
            previous['status'], '' if code is None else ' (exit %s)' % code))
    # A saved step error still holds a request that has since been answered.
    settled = {item['step_id'] for item in result['approvals']
               if not item['pending'] and not item.get('error')}
    quiet = {}
    for step in result['steps']:
        if (result['status'] == 'running' and not step['error']
                and step['status'] in ('DONE', 'pending')):
            quiet.setdefault(step['status'], []).append(step['step_id'])
            continue
        line = '%s %s' % (step['step_id'], step['status'])
        if (step['status'] in LIVE_STEPS or step.get('max_rounds')) and step['phase']:
            line += ' (%s)' % engine.phase_label(step)
        if step.get('review_status') and step['status'] in ('DONE', 'FAILED'):
            line += ' (review: %s)' % step['review_status']
        if step['error'] and (step['step_id'] not in settled or step['status'] == 'FAILED'):
            error, cut = SCRIPT_OUTPUT.subn(r'\1', step['error'])
            line += ': ' + error
            if cut and result.get('state_path'):
                path_of = (engine.setup_log_path if 'Setup failed' in error
                           else engine.verify_log_path)
                log = path_of(result['state_path'], step['step_id'])
                if log.is_file():
                    line += '; log: %s' % log
        lines.append(line)
    for status, ids in quiet.items():
        if len(ids) == 1:
            lines.append('%s %s' % (ids[0], status))
        else:
            latest = 'last listed: ' + ids[-1] if status == 'DONE' else 'first: ' + ids[0]
            lines.append('%s: %d (%s)' % (status, len(ids), latest))
    for item in result['approvals']:
        if item['pending']:
            try:
                directory = engine.lookup(item['worker_id'], result['run_id']).worker_dir
            except (OSError, ValueError):
                directory = None
            lines.append(engine.format_permission(item['pending'], directory=directory, compact=False))
        else:
            lines.append('%s: %s' % (item['step_id'],
                                     item.get('error') or 'no unanswered approval request'))
    for item in result['steer']:
        line = 'STEER %s %s: %s' % (item['step_id'], item['request_id'], item['status'])
        lines.append(line + (' (%s)' % item['reason'] if item['reason'] else ''))
    if result['exit_code'] is not None:
        lines.append('EXIT: %s' % result['exit_code'])
    # Keep distinct failure details even when approvals or other errors coexist.
    if result['error'] and not any(result['error'] in line for line in lines):
        lines.append('OUTPUT: ' + result['error'])
    if result['status'] == 'needs_input':
        then = 'check status again.' if result['running'] else 'rerun the same command and state.'
        unread = [item['worker_id'] for item in result['approvals']
                  if not item['pending'] and item.get('error')]
        if any(item['pending'] for item in result['approvals']):
            lines.append('NEXT: show each request to the user; after their decision run approve, '
                         'then ' + then)
        elif unread:
            lines.append('NEXT: run inspect %s; the request could not be read.' % unread[0])
        else:
            lines.append('NEXT: nothing left to approve; ' + then)
    elif result.get('next'):
        lines.append('NEXT: ' + result['next'])
    elif result['status'] == 'timeout':
        lines.append('NEXT: Inspect the files, then rerun the same command and state.')
    elif result['status'] == 'failed':
        lines.append(engine.FAILED_NEXT)
    if result['log']:
        lines.append('LOG: ' + result['log'])
    if result.get('wake'):
        lines.append('wake: unavailable')
    if result.get('report_id'):
        notice = bug_report.notice(result['report_id'])
        if notice:
            lines.append(notice)
    return '\n'.join(lines)  # never cut: each request line already points to its full text


def overview(redact=False):
    runs = []
    for state in recent_states():
        try:
            if not record_path(state).is_file():
                continue
            run = snapshot(state, redact=redact)
            if isinstance(run['status'], str):
                runs.append(run)
        except (OSError, ValueError, TypeError, KeyError, AttributeError, OverflowError):
            continue  # Missing or unreadable records should not hide other runs.
    now = datetime.datetime.now(datetime.timezone.utc)
    workers = []
    for row in worker_watch.collect(rt.runtime_root(), now, now):
        directory = row['dir']
        worker = dict(worker_id=directory.name, run_id=directory.parents[1].name,
                      status=row['label'], name=row['name'], step=row['step'],
                      elapsed=row['elapsed'], action=row['action'])
        if redact:
            worker = api._redact_result(worker, api._secrets(os.environ, *api._saved_envs(directory)))
        workers.append(worker)
    return dict(mode='overview', runs=runs, workers=workers)


def format_overview(data):
    def line(*values):
        return ' | '.join(worker_watch._clean(value) for value in values)

    lines = []
    if data['runs']:
        lines.append('RUNS (active/recent):')
        for run in data['runs']:
            steps = run['steps']
            done = sum(step['status'] == 'DONE' for step in steps)
            lines.append(line('STATUS: ' + run['status'], run['command'] or '-',
                              f'{done}/{len(steps)}', run['state_path']))
            if run.get('report_id'):
                notice = bug_report.notice(run['report_id'], brief=True)
                if notice:
                    lines[-1] += ' | ' + notice
    if data['workers']:
        lines.append('WORKERS (active/waiting/recent):')
        for worker in data['workers']:
            lines.append(line(worker['status'], worker['worker_id'], worker['name'],
                              worker['step'], worker['elapsed'], worker['action']).rstrip(' |'))
    return '\n'.join(lines) if lines else 'STATUS: idle (no active or recent runs)'


def cmd_status(args):
    if args.state is None:
        print(format_overview(overview()))
        return
    result = watch(args.state, args.wait, args.request, wakeable=args.wake)
    if result.get('wake') == 'early':
        print('STATUS: running | still running\nNEXT: ' + WOKE)
        return
    print(format_status(result))


def json_status(args):
    if args.state is None:
        return 0, overview(redact=True), None
    return 0, watch(args.state, args.wait, args.request, redact=True, wakeable=args.wake), None


if __name__ == '__main__':
    sys.exit(child(sys.argv[1:]))
