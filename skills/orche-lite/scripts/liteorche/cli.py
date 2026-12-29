"""Command-line interface for the standalone coordinator."""

import argparse
from contextlib import redirect_stderr, redirect_stdout
import datetime
import hashlib
import json
import math
from pathlib import Path
import re
import secrets
import sys
import tempfile

from . import api, detach, orchestration as engine, profiles, runtime as rt, steer, usage
from .api import build_ask_prompt, parse_iso_utc
from .git_checks import GitError
from .supervisor import cancel_worker, wait_worker
from .watch import WAITING_EXPIRE_SECONDS, _supervisor_dead, _time, watch
from .platform_compat import resolve_safe_executable


def detect_cli(name):
    try:
        return resolve_safe_executable(name)
    except (OSError, ValueError):
        return None


def create_once(path, text, dry_run):
    if dry_run:
        action = 'Would keep' if path.exists() or path.is_symlink() else 'Would create'
    else:
        path.parent.mkdir(parents=True, exist_ok=True)
        try:
            if text is None:
                path.mkdir()
            else:
                with path.open('x', encoding='utf-8') as stream:
                    stream.write(text)
            action = 'Created'
        except FileExistsError:
            action = 'Already exists; kept unchanged:'
    print(action, str(path) + ('/' if text is None else ''))


def cmd_init(args):
    roster = {name: {'provider': name} for name in profiles.AUTH_HINTS if detect_cli(name)}
    print('Detected:', ', '.join(roster) or 'none')
    print('Proposed profiles (CLI defaults):')
    print(profiles.format_profiles_table(roster))
    print('omp is not a built-in provider; install pi for the pi profile.')
    if not roster:
        print('No supported CLI found. Install one on PATH, then run init if the file is absent')
        print('or add a profile manually if it already exists.')
    config = profiles.default_home() / profiles.GLOBAL_FILENAME
    create_once(config, json.dumps({'profiles': roster}, indent=2) + '\n', args.dry_run)
    updates = {key: getattr(args, key) for key in profiles.SETTING_LIMITS
               if getattr(args, key, None) is not None}
    if updates:
        if not args.dry_run:
            profiles.save_settings(config, updates)
        print('Would set' if args.dry_run else 'Set', json.dumps(updates))
    init_permissions(config, args)
    if args.workflow:
        for filename, title, purpose in [
            ('PLAN.md', 'Plan', 'The approved spec and steps for the current task.'),
            ('BOARD.md', 'Progress', 'Live status and next step only. Keep this file to at most 20 lines.'),
            ('NOTES.md', 'Notes', 'Investigation for the current step only. Do not list to-dos.'),
            ('BACKLOG.md', 'Backlog', 'Follow-up work only.'),
            ('DEAD_ENDS.md', 'Dead Ends', 'Permanent do-not-retry constraints only.'),
        ]:
            create_once(Path('workflow') / filename, f'# {title}\n<!-- {purpose} -->\n', args.dry_run)
        create_once(Path('workflow/history'), None, args.dry_run)


NO_PERMISSION_SWITCH = ('pi and generic providers have no permission switch; '
                        'this choice does not change them. For both ask and auto, '
                        'agy defaults to auto (commands run without approval); '
                        'codex uses the workspace sandbox.')


def ask_permissions():
    """Prompt until the user picks; end of input leaves the choice unset."""
    print('Worker permissions for implementation steps:')
    print('  1 ask    - stop for each risky command')
    print('  2 auto   - routine work proceeds, risky actions are blocked or asked (recommended)')
    print('  3 bypass - never asks; destructive commands run without confirmation')
    print(NO_PERMISSION_SWITCH)
    choices = dict(zip('123', profiles.PERMISSION_CHOICES))
    while True:
        try:
            answer = input('Choose 1, 2 or 3: ').strip().lower()
        except EOFError:
            print()
            return None
        if answer in choices or answer in profiles.PERMISSION_CHOICES:
            return choices.get(answer, answer)


def permissions_hint():
    # No "a|b|c": pasted into a shell, those would be pipes.
    return rt.permissions_command('CHOICE') + '  (CHOICE: ask, auto or bypass)'


def init_permissions(config, args):
    choice = args.permissions
    if choice:
        if args.dry_run:
            print('Would set permissions:', choice)
        else:
            profiles.save_permissions(config, choice)
            print('Permissions set:', choice)
    else:
        try:
            stored = profiles.load_permissions()
            if not stored and config.exists():
                profiles.check_permissions_writable(json.loads(config.read_text(encoding='utf-8')))
        except profiles.ProfileError as exc:
            print('Permissions not set:', exc)
            return
        if not stored and not args.dry_run and sys.stdin.isatty() and sys.stdout.isatty():
            stored = ask_permissions()
            if stored:
                profiles.save_permissions(config, stored)
        if stored:
            print('Permissions:', stored)
        else:
            print('Permissions: still unset. Set with:', permissions_hint())
    print(NO_PERMISSION_SWITCH)


def cmd_doctor(args):
    print('CLI / authentication hints (not verified):')
    detected = []
    for name in profiles.AUTH_HINTS:
        executable = detect_cli(name)
        if executable:
            detected.append(name)
        print(f"  {name}: {executable or 'not found'}; auth: {profiles.auth_hint(name)}")
    roster = profiles.check_profiles(Path.cwd())
    generic = profiles.load_providers()
    for name, spec in generic.items():
        print(f"  {name} (generic): {detect_cli(spec['command'][0]) or 'not found'}; "
              f"read-only: {'yes' if 'read_only_args' in spec else 'no'}; "
              f"resume: {'yes' if 'resume_args' in spec else 'no'}")
    print('Permissions:', profiles.load_permissions()
          or 'unset; set with: ' + permissions_hint())
    print(NO_PERMISSION_SWITCH)
    env_warnings = rt.preflight_environment(roster)
    if env_warnings:
        print('Environment warnings:')
        for warning in env_warnings:
            print('  ' + warning)
    else:
        print('Environment: OK')
    if not roster:
        print('Profiles: none. Run init or add a profile to profiles.json.')
        if detected:
            print('Usable by direct name (authentication unverified):', ', '.join(detected))
        return 1
    missing = set()
    for name, entry in roster.items():
        provider = entry['provider']
        default = generic[provider]['command'][0] if provider in generic else provider
        if not detect_cli(entry.get('executable') or default):
            missing.add(name)
        status = 'executable unavailable' if name in missing else 'OK'
        print(f"Profile {name} ({provider}): {status}; auth: {profiles.auth_hint(provider, entry.get('env'))}")
    if not args.smoke:
        return int(bool(missing))
    if args.profile not in roster or args.profile in missing:
        raise ValueError('--smoke requires --profile with an available configured profile')
    worker = engine.dispatch('smoke-' + secrets.token_hex(8),
                             {'provider': args.profile, 'read_only': True},
                             'Reply only OK. Do not use tools.', {}, lambda: None)
    rc = cmd_wait(argparse.Namespace(agent_id=worker, timeout=60))
    if rc:
        print('Smoke worker:', worker)
        return rc
    reply = engine.extract_reply(worker)
    engine.archive_quietly(worker)
    if not reply.strip():
        raise ValueError('Smoke test: empty reply')
    print('Smoke test: reply received')


def cmd_profiles(args):
    print(profiles.format_profiles_table(profiles.load_profiles(project_dir=Path.cwd())))


def cmd_usage(args):
    summary = usage.summarize_usage(rt.runtime_root(), args.since_hours)
    print(format_usage(summary, usage.load_and_run_usage_probes()))


def format_usage(summary, probes):
    def short(value, limit=60):
        return engine._one_line(str(value))[:limit]

    lines = []
    for probe in probes:
        line = ' '.join(short(value) for value in
                        (probe.get('name'), probe.get('provider'), probe.get('label')) if value)
        if probe.get('status') == 'ok':
            left = probe.get('remaining_percent')
            line += ' remaining=' + ('unknown' if left is None else '%s%%' % left)
            if probe.get('reset_at'):
                line += ' reset=' + short(probe['reset_at'])
        else:
            # A probe's stderr may hold anything, so only its exit code is shown.
            line += ' ERROR: ' + short(str(probe.get('error')).split(':')[0], 80)
        lines.append(line)
    if not probes:
        lines.append('probes: none (no quota data)')
    total = summary.get('total') or {}
    parts = ['%s=%s' % (label, total[key]) for label, key in (
        ('runs', 'runs'), ('in', 'input_tokens'), ('out', 'output_tokens'),
        ('cached', 'cached_tokens'), ('cache_write', 'cache_creation_tokens'), ('cost_usd', 'cost_usd'))
        if total.get(key) is not None]
    lines.append('ledger: ' + (' '.join(parts) or 'empty'))
    return '\n'.join(lines)


def cmd_launch(args):
    prompt = args.brief_file.read_text(encoding='utf-8')
    print(engine.dispatch(args.run_id, vars(args), prompt, {}, lambda: None))


def cmd_send(args):
    message = getattr(args, 'message', None)
    if message is None:
        message = args.brief_file.read_text(encoding='utf-8')
    engine.send(args.agent_id, message)


def print_inspection(result):
    result = result.shown or result
    ctx = result['context_tokens']
    print('status:', result['status'], 'ctx:', 'unknown' if ctx is None else ctx,
          'idle_sec:', result['idle_sec'])
    if result['pending']:
        print(engine.format_permission(result['pending']))


def text_call(func, *args, **kwargs):
    """Call an api function, still showing the status line it read before failing."""
    try:
        return func(*args, **kwargs)
    except Exception as exc:
        if getattr(exc, 'inspection', None):
            print_inspection(exc.inspection)
        raise


def wait_code(result):
    if result['timed_out']:
        return 124
    return 0 if result['status'] == rt.COMPLETED else 1


def cmd_inspect(args):
    print_inspection(text_call(api.inspect, args.agent_id, redact_output=False))


def cmd_wait(args):
    try:
        result = text_call(api.wait, args.agent_id, args.timeout, waiter=wait_worker,
                           redact_output=False)
    except api.LiteOrcheError as exc:
        if exc.result is not None:
            print_inspection(exc.result)
            return exc.exit_code
        raise
    code = wait_code(result)
    if code:
        print_inspection(result)
        return code


def approval_ids(args):
    if args.attempt_id is not None and args.request_id is not None:
        return args.attempt_id, args.request_id
    try:
        pending = api.inspect(args.agent_id, redact_output=False).get('pending')
    except api.LiteOrcheError:
        pending = None
    if not pending or not pending.get('attempt_id') or not pending.get('request_id'):
        raise ValueError('No pending approval with both an attempt and a request ID')
    for name in ('attempt_id', 'request_id'):
        explicit = getattr(args, name)
        if explicit is not None and explicit != pending[name]:
            raise ValueError(f"--{name.replace('_', '-')} does not match the pending approval")
    return pending['attempt_id'], pending['request_id']


def cmd_approve(args):
    attempt_id, request_id = approval_ids(args)
    api.approve(args.agent_id, attempt_id, request_id,
                args.decision, args.sandbox, out=sys.stdout, redact_output=False)


def steer_worker(args):
    message = getattr(args, 'message', None)
    if message is None:
        message = args.message_file.read_text(encoding='utf-8-sig')
    try:
        return steer.request_steer(args.state, message, args.step)
    except steer.Refused as exc:
        raise api.LiteOrcheError(str(exc), code='steer_refused') from exc


def cmd_steer(args):
    result = steer_worker(args)
    if result['delivery'] == 'delivered':
        print(f"DELIVERED {result['step_id']}: the worker session was resumed with the instruction.")
    else:
        print(f"QUEUED {result['step_id']}: not delivered yet; the run output reports the outcome.")
    print('REQUEST:', result['request_id'])
    # A resolved request would make every repeated wait return at once.
    pending = None if result['delivery'] == 'delivered' else result['request_id']
    print('CHECK:', detach.status_command(args.state.resolve(), pending))


def cmd_cancel(args):
    print(api.cancel(args.agent_id, canceller=cancel_worker)['status'])


def cmd_archive(args):
    store = engine.lookup(args.agent_id, args.run_id)
    if engine.archived(store):
        print('ARCHIVED: already')
    elif store.read_state()['status'] != rt.COMPLETED:
        print(f"SKIPPED_NON_IDLE: {args.agent_id}({store.check_liveness()})")
    else:
        ok, error = engine.archive_quietly(args.agent_id)
        if not ok:
            raise ValueError(error)
        print('ARCHIVED:', args.agent_id)


def _dead_for_cleanup(state, liveness, now=None):
    dead = _supervisor_dead(state)
    if type(state.get('supervisor_pid')) is int and not dead:
        return False
    if liveness in (rt.STARTING, rt.RUNNING, rt.WAITING_PERMISSION) and not dead:
        return False
    status = state.get('status')
    if status in (rt.RETRY_WITH_APPROVAL, rt.WAITING_INPUT):
        ended = _time(state.get('ended_at')) or _time(state.get('updated_at'))
        if now is None:
            now = datetime.datetime.now(datetime.timezone.utc)
        return ended is not None and (now - ended).total_seconds() > WAITING_EXPIRE_SECONDS
    return (status in (rt.COMPLETED, rt.FAILED, rt.CRASHED, rt.CANCELLED)
            or (dead and status in (rt.STARTING, rt.RUNNING, rt.WAITING_PERMISSION)))


def cmd_cleanup(args):
    count, skipped = 0, []
    if args.run_id is not None:
        workers = rt.runtime_root() / 'runs' / rt._component(args.run_id) / 'workers'
        for path in workers.glob('*/state.json'):
            store = engine.lookup(path.parent.name, args.run_id)
            if engine.archived(store):
                continue
            ok, _ = engine.archive_quietly(store.worker_id)
            if ok:
                count += 1
            else:
                skipped.append(f'{store.worker_id}({store.check_liveness()})')
    else:
        runs_dir = rt.runtime_root() / 'runs'
        for path in sorted(runs_dir.glob('*/workers/*/state.json')):
            rid, wid = path.parents[2].name, path.parent.name
            try:
                store = engine.lookup(wid, rid)
            except ValueError:
                continue
            if engine.archived(store):
                continue
            try:
                with engine.acquire_lock(store.worker_dir / 'dispatch.lock', blocking=False), \
                        engine.acquire_lock(store.lock_path, blocking=False):
                    if engine.archived(store):
                        continue
                    state = store.read_state()
                    liveness = store.check_liveness()
                    if _dead_for_cleanup(state, liveness):
                        engine.atomic_write_json(store.worker_dir / 'archived.json',
                                                 {'archived': True})
                        count += 1
                    else:
                        skipped.append(f'{wid}({liveness})')
            except BlockingIOError:
                skipped.append(f'{wid}({store.check_liveness()})')
                continue
    print('ARCHIVED:', count, 'SKIPPED_NON_IDLE:', ', '.join(skipped) or 'none')


def ask_worker(args, redact_output=True):
    question = read_question(args.question)
    if not question.strip():
        raise ValueError('empty question')
    return api.ask(question, provider=args.provider,
                   run_id=args.run_id, thinking=args.thinking, cwd=args.cwd,
                   timeout=args.timeout, waiter=wait_worker, redact_output=redact_output)


def cmd_ask(args):
    try:
        result = text_call(ask_worker, args, redact_output=False)
    except api.LiteOrcheError as exc:
        if exc.result is None:
            raise
        if exc.code == 'empty_reply':
            print('ask: empty reply', file=sys.stderr)
            return exc.exit_code
        if not isinstance(exc.result, api.Inspection):
            raise
        print_inspection(exc.result)
        if 'worker_id' in exc.result:
            print('WORKER:', exc.result['worker_id'], file=sys.stderr)
        return exc.exit_code
    rc = wait_code(result)
    if rc:
        print_inspection(result)
        print('WORKER:', result['worker_id'], file=sys.stderr)
        return rc
    reply = result['reply']
    if not reply.strip():
        print('ask: empty reply', file=sys.stderr)
        return 1
    print(cap_ask_output(reply))


def debate_worker(args, redact_output=True):
    question = read_question(args.question)
    if not question.strip():
        raise ValueError('empty question')
    return api.debate(question, args.participants, run_id=args.run_id,
                      thinking=args.thinking, cwd=args.cwd, timeout=args.timeout,
                      rounds=args.rounds,
                      waiter=wait_worker, redact_output=redact_output)


def format_debate(result):
    lines = []
    for rnd in result.get('rounds', []):
        lines.append(f"Round {rnd['round']}")
        for answer in rnd.get('answers', []):
            lines.append(f"[{answer['label']}]\n{cap_ask_output(answer['reply'])}")
    labels = result.get('labels') or {}
    if labels:
        lines.append('Labels: ' + ', '.join(
            f"{label}={name}" for label, name in labels.items()))
    return '\n'.join(lines)


def cmd_debate(args):
    result = text_call(debate_worker, args, redact_output=False)
    print(format_debate(result))


DETACH_HELP = 'Run in the background and return at once; follow it with status'
PEEK_MAX_LINES = 200
PEEK_MAX_BYTES = 8192
ASK_LIMIT = 2048

def cmd_peek(args):
    path = Path(args.file)
    if args.start < 1:
        sys.stderr.write("peek: --start must be >= 1\n")
        sys.exit(2)
    if args.lines < 1:
        sys.stderr.write("peek: --lines must be >= 1\n")
        sys.exit(2)
    if not path.is_file():
        sys.stderr.write(f"peek: not a file: {path}\n")
        sys.exit(2)
    try:
        with path.open("rb") as f:
            head = f.read(PEEK_MAX_BYTES)
    except OSError as exc:
        sys.stderr.write(f"peek: cannot read {path}: {exc}\n")
        sys.exit(2)
    if b"\x00" in head:
        sys.stderr.write(f"peek: binary file: {path}\n")
        sys.exit(2)
    max_lines = min(args.lines, PEEK_MAX_LINES)
    note = "[peek truncated]\n"
    body_limit = PEEK_MAX_BYTES - len(note.encode("utf-8"))
    out = []
    size = 0
    truncated = False
    lineno = 0
    try:
        with path.open("r", encoding="utf-8") as f:
            for _ in range(args.start - 1):
                if not f.readline():
                    break
                lineno += 1
            remaining = max_lines
            while remaining > 0:
                line = f.readline()
                if not line:
                    break
                lineno += 1
                entry = f"{lineno}: {line.rstrip(chr(10))}\n"
                entry_bytes = len(entry.encode("utf-8"))
                if size + entry_bytes > body_limit:
                    truncated = True
                    break
                out.append(entry)
                size += entry_bytes
                remaining -= 1
            if not truncated and f.readline():
                truncated = True
    except OSError as exc:
        sys.stderr.write(f"peek: cannot read {path}: {exc}\n")
        sys.exit(2)
    except UnicodeDecodeError:
        sys.stderr.write(f"peek: binary or non-UTF-8 file: {path}\n")
        sys.exit(2)
    if truncated:
        out.append(note)
    sys.stdout.write("".join(out))


def read_question(value):
    if value.startswith("@"):
        return Path(value[1:]).read_text(encoding="utf-8")
    return value


def cap_ask_output(text, limit=ASK_LIMIT):
    data = text.encode("utf-8")
    if len(data) <= limit:
        return text
    digest = hashlib.sha256(data).hexdigest()[:12]
    log_path = Path(tempfile.gettempdir()) / f"orche-output-{digest}.log"
    try:
        if not log_path.exists() or log_path.read_bytes() != data:
            log_path.write_bytes(data)
    except OSError:
        pass
    unverified = ""
    for line in reversed(text.splitlines()):
        if re.match(r"(?i)^\s*(?:[-*]\s*)?Unverified\s*:", line):
            unverified = line.strip()
            break
    notice = f"\n[truncated; full log: {log_path}]"
    tail = notice + ("\n" + unverified if unverified else "") + "\n"
    budget = limit - len(tail.encode("utf-8"))
    if budget < 0:
        if unverified:
            raw = ("\n" + unverified + "\n").encode("utf-8")
            if len(raw) <= limit:
                return raw.decode("utf-8", "ignore").lstrip("\n")
            return raw[:limit].decode("utf-8", "ignore")
        return notice.strip().encode("utf-8")[:limit].decode("utf-8", "ignore")
    return data[:budget].decode("utf-8", "ignore") + tail


def error_info(code, message):
    return {'code': code, 'message': message}


def wait_outcome(result):
    code = wait_code(result)
    if not code:
        return 0, result, None
    if result['timed_out']:
        error = error_info('timeout', 'Timed out waiting for worker')
    elif result['status'] in (rt.FAILED, rt.CANCELLED, rt.CRASHED):
        error = error_info('worker_failed', 'Worker ended with status ' + result['status'])
    elif result['pending']:
        error = error_info('waiting_for_approval', 'Worker is waiting for approval')
    # approval_submitted: a response is recorded or consumed.
    # approval_unavailable: nothing to approve now, and no response is known.
    elif result.submitted:
        error = error_info('approval_submitted',
                           'Approval response already submitted; wait again for the worker')
    else:
        error = error_info('approval_unavailable',
                           'No approval request is available; wait again for the worker')
    return code, result, error


def json_ask(args):
    result = ask_worker(args)
    if not wait_code(result) and not result['reply'].strip():
        return 1, result, error_info('empty_reply', 'ask: empty reply')
    return wait_outcome(result)


def json_debate(args):
    return 0, debate_worker(args), None


def json_inspect(args):
    return 0, api.inspect(args.agent_id), None


def json_wait(args):
    return wait_outcome(api.wait(args.agent_id, args.timeout, waiter=wait_worker))


def json_approve(args):
    attempt_id, request_id = approval_ids(args)
    return 0, api.approve(args.agent_id, attempt_id, request_id,
                          args.decision, args.sandbox), None


def json_steer(args):
    return 0, steer_worker(args), None


def json_cancel(args):
    return 0, api.cancel(args.agent_id, canceller=cancel_worker), None


def json_reply(args):
    result = api.reply(args.agent_id, args.tail, args.expect, args.kind)
    if result['valid'] is False:
        message = f"reply validation failed ({result['reason']})."
        return 2, result, error_info('reply_invalid', message)
    return 0, result, None


def json_run(args):
    return 0, api.run(args.plan, args.state, args.run_id, dry_run=args.dry_run,
                      notify_agent=args.notify_agent, out=sys.stderr,
                      _validate_run_id=False), None


def json_run_parallel(args):
    return 0, api.run_parallel(args.plan, args.state, args.run_id, args.max_parallel,
                               args.timeout, dry_run=args.dry_run, out=sys.stderr,
                               _validate_run_id=False), None


def json_merge(args):
    result = api.merge(args.state, approve=args.approve, commit=args.commit,
                       step_ids=args.step)
    if isinstance(result, dict) and result.get('ok') is False:
        return 1, result, error_info('failed', result.get('error') or 'merge failed')
    return 0, result, None


def json_clean(args):
    result = api.clean(args.state, approve=args.approve, force=args.force,
                       step_ids=args.step)
    if isinstance(result, dict) and result.get('ok') is False:
        return 1, result, error_info('failed', result.get('error') or 'clean failed')
    return 0, result, None


HANDLED_ERRORS = (GitError, OSError, ValueError, KeyError, TypeError, profiles.ProfileError)


def classify(exc):
    """Map an exception to (exit_code, error_code), shared by text and JSON output."""
    return api.classify_error(exc)


def json_safe(value):
    """Replace lone surrogates and non-finite numbers so any strict parser accepts them."""
    if isinstance(value, str):
        return value.encode('utf-16', 'surrogatepass').decode('utf-16', 'replace')
    if isinstance(value, dict):
        return {json_safe(key): json_safe(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [json_safe(item) for item in value]
    if isinstance(value, float) and not math.isfinite(value):
        return None
    return value


def emit_json(command, exit_code, result=None, error=None):
    envelope = dict(schema_version=1, ok=exit_code == 0, command=command,
                    exit_code=exit_code, result=result, error=error)
    # ASCII-only output survives any console encoding.
    sys.stdout.write(json.dumps(json_safe(envelope), ensure_ascii=True, allow_nan=False) + '\n')


class _Recorder:
    def __init__(self, stream):
        self.stream = stream
        self.parts = []

    def write(self, text):
        self.parts.append(text)
        return self.stream.write(text)

    def flush(self):
        self.stream.flush()


def run_json(command, handler):
    """Run handler and write exactly one JSON object to stdout.

    handler returns (exit_code, result, error), or a plain exit code. It may also
    raise or call sys.exit. Anything it prints goes to stderr.
    """
    stderr = sys.stderr
    recorder = _Recorder(stderr)
    result = error = None
    try:
        with redirect_stdout(stderr), redirect_stderr(recorder):
            outcome = handler()
        if isinstance(outcome, tuple):
            exit_code, result, error = outcome
        else:
            exit_code = outcome or 0
    except SystemExit as exc:
        if exc.code is None or isinstance(exc.code, int):
            exit_code = exc.code or 0
        else:
            exit_code = 1
            recorder.write(f'{exc.code}\n')
    except Exception as exc:
        exit_code, name = classify(exc)
        message = str(exc) or type(exc).__name__
        result = getattr(exc, 'result', None)
        error = error_info(name, message)
        stderr.write(f'{command}: {message}\n')
    if exit_code and error is None:
        name = {2: 'invalid_request', 124: 'timeout'}.get(exit_code, 'failed')
        message = ''.join(recorder.parts).strip() or f'{command} exited with {exit_code}'
        error = error_info(name, message)
    emit_json(command, exit_code, result, error)
    return exit_code


class _Parser(argparse.ArgumentParser):
    def _get_option_tuples(self, option_string):
        # --json is exact only, so a mistyped option cannot start a command.
        return [match for match in super()._get_option_tuples(option_string)
                if match[1] != '--json']

    def error(self, message, *, code='usage'):
        try:
            super().error(message)
        except SystemExit as exc:
            exc.message = message
            exc.error_code = code
            raise


def add_json(parser, handler):
    # Hidden so that help and usage text stay unchanged without --json.
    parser.add_argument('--json', action='store_true', help=argparse.SUPPRESS)
    parser.set_defaults(json_func=handler)


ALIASES = {'parallel': 'run-parallel', 'batch': 'run-batch'}


def json_command(argv, commands):
    """The subcommand of a rejected command line that asked for JSON, else None."""
    name = next((token for token in argv if not token.startswith('-')), None)
    command = ALIASES.get(name, name)
    if command not in commands:
        return None
    for token in argv:
        if token == '--':
            break
        if token.split('=', 1)[0] == '--json':
            return command
    return None


def add_input(parser, name, *short, required=True, help=None, **kwargs):
    """Accept a value in its positional slot or via the original option."""
    parser.add_argument(name + '_pos', nargs='?', metavar=name, **kwargs)
    parser.add_argument(*short, '--' + name, help=help, **kwargs)
    inputs = parser.get_default('inputs') or ()
    parser.set_defaults(inputs=(*inputs, (name, required)))


def resolve_inputs(args, parser):
    for name, required in getattr(args, 'inputs', ()):
        positional, option = getattr(args, name + '_pos'), getattr(args, name)
        if positional is not None and option is not None and positional != option:
            parser.error(f'{name} and --{name} differ', code='invalid_request')
        value = option if option is not None else positional
        if required and value is None:
            parser.error(f'{name} or --{name} is required')
        setattr(args, name, value)
    if args.cmd in ('send', 'steer'):
        file_option = 'brief-file' if args.cmd == 'send' else 'message-file'
        if getattr(args, file_option.replace('-', '_')) is None:
            if args.message is None:
                parser.error(f'message, --message or --{file_option} is required')
        elif args.message is not None:
            parser.error(f'message and --{file_option} cannot be used together',
                         code='invalid_request')


def new_run_id():
    return f"r{datetime.datetime.now():%Y%m%d%H%M%S}-{secrets.token_hex(2)}"


def cmd_run_id(_args):
    print(new_run_id())


def invoke(args, func):
    if args.cmd in detach.COMMANDS and args.state is None:
        args.state = Path(tempfile.gettempdir()).resolve() / f'orche-{secrets.token_hex(12)}.json'
        if args.run_id is None:
            args.run_id = new_run_id()
        if (not args.detach or getattr(args, 'dry_run', False)) and not getattr(args, 'json', False):
            print('STATE:', args.state)
    if args.cmd in ('ask', 'debate', 'run-batch') and args.run_id is None:
        # Run and run-parallel already handle omitted IDs with an explicit state.
        saved = None
        if args.cmd == 'run-batch' and args.state.exists():
            data = json.loads(args.state.read_text(encoding='utf-8'))
            if not isinstance(data, dict) or not data.get('run_id'):
                raise ValueError('state has no run_id')
            saved = data['run_id']
        args.run_id = saved or new_run_id()
    return func(args)


def main(argv=None):
    parser = _Parser(description="Standalone Orche-lite coordinator.")
    sub = parser.add_subparsers(dest="cmd", required=True)

    init = sub.add_parser('init', help='Create missing profiles without launching CLIs')
    init.add_argument('-n', '--dry-run', action='store_true', help='Preview without writing files')
    init.add_argument('--workflow', action='store_true', help='Also create missing workflow files')
    for name, limit in profiles.SETTING_LIMITS.items():
        init.add_argument('--' + name.replace('_', '-'), type=int, choices=range(1, limit + 1))
    init.add_argument('--permissions', choices=profiles.PERMISSION_CHOICES,
                      help='Set or change the worker permission choice')
    init.set_defaults(func=cmd_init)
    doctor = sub.add_parser('doctor', allow_abbrev=False, help='Check CLIs, profiles and local auth hints')
    doctor.add_argument('--smoke', action='store_true', help='Send one model request (uses tokens)')
    doctor.add_argument('--profile', help='Configured profile required for --smoke')
    doctor.set_defaults(func=cmd_doctor)
    sub.add_parser("profiles").set_defaults(func=cmd_profiles)
    p_usage = sub.add_parser('usage')
    p_usage.add_argument('--since-hours', type=float)
    p_usage.set_defaults(func=cmd_usage)

    approve = sub.add_parser('approve')
    approve.add_argument('agent_id')
    approve.add_argument('--attempt-id')
    approve.add_argument('--request-id')
    add_input(approve, 'decision', choices=('allow', 'deny'))
    approve.add_argument('--sandbox', choices=('read-only', 'workspace-write'),
                         help='Codex sandbox for one retry only, not a single-command grant')
    approve.set_defaults(func=cmd_approve)
    add_json(approve, json_approve)

    cancel = sub.add_parser('cancel')
    cancel.add_argument('agent_id')
    cancel.set_defaults(func=cmd_cancel)
    add_json(cancel, json_cancel)

    p_steer = sub.add_parser('steer', help="Redirect a running run step without restarting it")
    add_input(p_steer, 'state', type=Path)
    add_input(p_steer, 'message', '-m', required=False)
    p_steer.add_argument('--step')
    p_steer.add_argument('--message-file', type=Path)
    p_steer.set_defaults(func=cmd_steer)
    add_json(p_steer, json_steer)

    p_status = sub.add_parser('status', help='Read-only overview or progress of one run')
    add_input(p_status, 'state', type=Path, required=False)
    p_status.add_argument('-w', '--wait', type=float, default=0,
                          help='Seconds to wait for something to act on, at most 1200')
    p_status.add_argument('--wake', action='store_true',
                          help='Experimental: also return early on user input; waits at most 270 s')
    p_status.add_argument('--request', help='Also return once this steer request is resolved')
    p_status.set_defaults(func=detach.cmd_status)
    add_json(p_status, detach.json_status)

    sub.add_parser("run-id").set_defaults(func=cmd_run_id)

    p_watch = sub.add_parser('watch', help='Live read-only view of workers')
    p_watch.add_argument('-1', '--once', action='store_true', help='Print one snapshot and exit')
    p_watch.add_argument('-a', '--all', dest='show_all', action='store_true',
                         help='Show archived, stale and expired workers')
    p_watch.set_defaults(func=lambda args: watch(args.once, show_all=args.show_all))

    launch = sub.add_parser("launch")
    for name in ("run-id", "title", "provider"):
        launch.add_argument(f"--{name}", required=True)
    for name in ("mode", "thinking", "cwd", "step-id"):
        launch.add_argument(f"--{name}")
    launch.add_argument("--brief-file", type=Path, required=True)
    launch.set_defaults(func=cmd_launch)

    send = sub.add_parser("send")
    send.add_argument("agent_id")
    add_input(send, 'message', '-m', required=False)
    send.add_argument("--brief-file", type=Path)
    send.set_defaults(func=cmd_send)

    wait = sub.add_parser("wait")
    wait.add_argument("agent_id")
    wait.add_argument("--timeout", type=int, default=540)
    wait.set_defaults(func=cmd_wait)
    add_json(wait, json_wait)

    p_ins = sub.add_parser("inspect")
    p_ins.add_argument("agent_id")
    p_ins.set_defaults(func=cmd_inspect)
    add_json(p_ins, json_inspect)

    p_rep = sub.add_parser("reply")
    p_rep.add_argument("agent_id")
    p_rep.add_argument("--tail", type=int, default=20)
    p_rep.add_argument("--expect", default="")
    p_rep.add_argument("--kind", choices=["impl", "review"], default="")
    p_rep.set_defaults(func=engine.cmd_reply)
    add_json(p_rep, json_reply)

    p_snap = sub.add_parser("snapshot")
    p_snap.add_argument("snap_file")
    p_snap.set_defaults(func=engine.cmd_snapshot)

    p_chk = sub.add_parser("check-files")
    p_chk.add_argument("--snapshot", required=True)
    p_chk.add_argument("--allow", nargs="*", default=[])
    p_chk.add_argument("--require-change", action="store_true")
    p_chk.add_argument("--no-commit", action="store_true")
    p_chk.set_defaults(func=engine.cmd_check_files)

    p_arc = sub.add_parser("archive")
    p_arc.add_argument("run_id")
    p_arc.add_argument("agent_id")
    p_arc.set_defaults(func=cmd_archive)

    p_cln = sub.add_parser("cleanup")
    p_cln.add_argument("run_id", nargs='?', default=None)
    p_cln.set_defaults(func=cmd_cleanup)

    lock = sub.add_parser("lock")
    lock.add_argument("key")
    lock.add_argument("command", nargs=argparse.REMAINDER)
    lock.set_defaults(func=engine.cmd_lock)

    batch = sub.add_parser('run-batch', aliases=['batch'])
    batch.add_argument('--run-id')
    add_input(batch, 'spec', type=Path)
    add_input(batch, 'state', type=Path, required=False)
    batch.add_argument('--timeout', type=int, default=540)
    batch.add_argument('-d', '--detach', action='store_true', help=DETACH_HELP)
    batch.set_defaults(func=engine.cmd_run_batch)

    p_peek = sub.add_parser("peek")
    p_peek.add_argument("file")
    p_peek.add_argument("--start", type=int, default=1)
    p_peek.add_argument("--lines", type=int, default=200)
    p_peek.set_defaults(func=cmd_peek)

    p_ask = sub.add_parser("ask")
    p_ask.add_argument('--run-id')
    add_input(p_ask, 'provider', '-p')
    add_input(p_ask, 'question', '-q')
    p_ask.add_argument('-t', '--thinking')
    p_ask.add_argument('--cwd')
    p_ask.add_argument('--timeout', type=int, default=180)
    p_ask.set_defaults(func=cmd_ask)
    add_json(p_ask, json_ask)

    p_debate = sub.add_parser("debate")
    p_debate.add_argument('--run-id')
    add_input(p_debate, 'participants', help='Comma-separated 2-3 profiles or providers')
    add_input(p_debate, 'question', '-q')
    p_debate.add_argument('-t', '--thinking')
    p_debate.add_argument('--cwd')
    p_debate.add_argument('--rounds', type=int, default=api._DEFAULT_ROUNDS)
    p_debate.add_argument('--timeout', type=int, default=180)
    p_debate.set_defaults(func=cmd_debate)
    add_json(p_debate, json_debate)

    p_run = sub.add_parser("run")
    add_input(p_run, 'plan', type=Path)
    add_input(p_run, 'state', type=Path, required=False)
    p_run.add_argument('--run-id')
    p_run.add_argument('-n', '--dry-run', action='store_true')
    p_run.add_argument('--notify-agent')
    p_run.add_argument('-d', '--detach', action='store_true', help=DETACH_HELP)
    p_run.set_defaults(func=engine.cmd_run)
    add_json(p_run, json_run)

    p_rp = sub.add_parser('run-parallel', aliases=['parallel'])
    add_input(p_rp, 'plan', type=Path,
              help='Each step requires allow; an empty list forbids file changes.')
    add_input(p_rp, 'state', type=Path, required=False)
    p_rp.add_argument('--run-id')
    p_rp.add_argument('--max-parallel', type=int)
    p_rp.add_argument('--timeout', type=int)
    p_rp.add_argument('-n', '--dry-run', action='store_true')
    p_rp.add_argument('-d', '--detach', action='store_true', help=DETACH_HELP)
    p_rp.set_defaults(func=engine.cmd_run_parallel)
    add_json(p_rp, json_run_parallel)

    p_merge = sub.add_parser("merge")
    add_input(p_merge, 'state', type=Path)
    p_merge.add_argument("--approve", action="store_true")
    p_merge.add_argument("--commit", action="store_true")
    p_merge.add_argument("--step", action="append")
    p_merge.set_defaults(func=engine.cmd_merge)
    add_json(p_merge, json_merge)

    p_clean = sub.add_parser("clean")
    add_input(p_clean, 'state', type=Path)
    p_clean.add_argument("--approve", action="store_true")
    p_clean.add_argument("--force", action="store_true")
    p_clean.add_argument("--step", action="append")
    p_clean.set_defaults(func=engine.cmd_clean)
    add_json(p_clean, json_clean)

    argv = list(sys.argv[1:] if argv is None else argv)
    try:
        args = parser.parse_args(argv)
        args.cmd = ALIASES.get(args.cmd, args.cmd)
        resolve_inputs(args, sub.choices[args.cmd])
    except SystemExit as exc:
        commands = {name for name, child in sub.choices.items()
                    if child.get_default('json_func')}
        message = getattr(exc, 'message', None)
        command = json_command(argv, commands)
        if message is None or command is None:
            raise
        emit_json(command, 2, error=error_info(exc.error_code, message))
        return 2
    func, json_func = getattr(args, 'func', None), getattr(args, 'json_func', None)
    if args.cmd in detach.COMMANDS and not getattr(args, 'dry_run', False):
        if args.detach:
            func, json_func = detach.cmd_detach, detach.json_detach
        else:
            func, json_func = detach.owned(func), detach.owned(json_func)
    if getattr(args, 'json', False):
        return run_json(args.cmd, lambda: invoke(args, json_func))
    try:
        return invoke(args, func) or 0
    except api.LiteOrcheError as exc:
        prefix = '' if exc.code == 'git_error' else f'{args.cmd}: '
        print(f'{prefix}{exc.message}', file=sys.stderr)
        return exc.exit_code
    except HANDLED_ERRORS as exc:
        prefix = '' if isinstance(exc, GitError) else f'{args.cmd}: '
        print(f'{prefix}{exc}', file=sys.stderr)
        return classify(exc)[0]
