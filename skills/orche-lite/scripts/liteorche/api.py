"""Worker operations returning plain dicts.

Nothing here prints or exits. Failures raise; worker outcomes are reported in
the returned dict. An exception may carry ``result`` (what is already known,
such as the worker ID) and ``inspection`` (status read before the failure).
"""

from collections.abc import Mapping
import datetime
import hashlib
import json
import os
from pathlib import Path
import re
import secrets
import time

from . import orchestration as engine, runtime as rt, steer
from .git_checks import GitError
from .platform_compat import merge_env, redact as _redact, secret_values as _secret_values
from .profiles import ProfileError
from .supervisor import cancel_worker, wait_worker


class LiteOrcheError(Exception):
    """Base failure raised by the Python API.

    Attributes: code (string error code), message, exit_code and result (the
    same result dict as the matching --json command, when known).
    """

    def __init__(self, message, *, code='error', exit_code=1, result=None):
        super().__init__(message)
        self.message = message
        self.code = code
        self.exit_code = exit_code
        self.result = result

    def __str__(self):
        return self.message


class InvalidRequestError(LiteOrcheError):
    def __init__(self, message, *, code='invalid_request', exit_code=2, result=None):
        super().__init__(message, code=code, exit_code=exit_code, result=result)


class ApprovalRequiredError(LiteOrcheError):
    def __init__(self, message, *, code='waiting_for_approval', exit_code=1, result=None):
        super().__init__(message, code=code, exit_code=exit_code, result=result)


class ApiTimeoutError(LiteOrcheError):
    def __init__(self, message, *, code='timeout', exit_code=124, result=None):
        super().__init__(message, code=code, exit_code=exit_code, result=result)


class WorkerFailedError(LiteOrcheError):
    def __init__(self, message, *, code='worker_failed', exit_code=1, result=None):
        super().__init__(message, code=code, exit_code=exit_code, result=result)


def classify_error(exc):
    """Map an exception to (exit_code, error_code), shared by CLI and API."""
    if isinstance(exc, LiteOrcheError):
        return exc.exit_code, exc.code
    if isinstance(exc, GitError):
        return 1, 'git_error'
    if isinstance(exc, engine.RunError):
        code = exc.code if isinstance(exc.code, int) and not isinstance(exc.code, bool) else 1
        if exc.status == 'NEEDS_INPUT':
            return code, 'waiting_for_approval'
        if code == 124:
            return 124, 'timeout'
        if code == 2:
            return 2, 'invalid_request'
        return code, 'run_error'
    if isinstance(exc, TimeoutError):
        return 124, 'timeout'
    if isinstance(exc, OSError):
        return 2, 'os_error'
    if isinstance(exc, RuntimeError):
        return 2, 'invalid_request'
    if isinstance(exc, (ValueError, KeyError, TypeError, ProfileError)):
        return 2, 'invalid_request'
    return 1, 'internal_error'


def _api_error(exc, result=None):
    if isinstance(exc, LiteOrcheError):
        if result is not None and exc.result is None:
            exc.result = result
        return exc
    exit_code, code = classify_error(exc)
    message = str(exc) or type(exc).__name__
    if code == 'timeout':
        error = ApiTimeoutError(message, result=result)
    elif code == 'waiting_for_approval':
        error = ApprovalRequiredError(message, code=code, exit_code=exit_code, result=result)
    elif code == 'worker_failed':
        error = WorkerFailedError(message, result=result)
    elif code == 'invalid_request':
        error = InvalidRequestError(message, code=code, exit_code=exit_code, result=result)
    else:
        error = LiteOrcheError(message, code=code, exit_code=exit_code, result=result)
    inspection = getattr(exc, 'inspection', None)
    if inspection is not None:
        error.inspection = inspection
    return error


def _check_env(env):
    if env is None:
        return
    if not isinstance(env, Mapping):
        raise InvalidRequestError('env must be a mapping')
    for key, value in env.items():
        if not isinstance(key, str) or not key or '=' in key or '\0' in key:
            raise InvalidRequestError('invalid env variable name: %r' % (key,))
        if not isinstance(value, str) or '\0' in value:
            raise InvalidRequestError('env value of %s must be a string without NUL' % key)
        try:
            key.encode('utf-8')
            value.encode('utf-8')
        except UnicodeEncodeError:
            raise InvalidRequestError('env variable %s must be UTF-8 encodable' % key)


def _absolute_home(home):
    """Fix a relative home now: children run in other directories."""
    if home is None:
        return None
    absolute = os.path.abspath(rt.expand_user(os.fspath(home), os.environ))
    return Path(absolute) if isinstance(home, os.PathLike) else absolute


def _absolute_env(env):
    """Fix a relative LITEORCHE_HOME now: children run in other directories."""
    _check_env(env)
    if env is None:
        return None
    normalized = dict(env)
    environ = merge_env(os.environ, normalized)
    for key, value in list(normalized.items()):
        if key == 'LITEORCHE_HOME' or (
                os.name == 'nt' and key.casefold() == 'liteorche_home'):
            if value:
                normalized[key] = os.path.abspath(rt.expand_user(value, environ))
    return normalized


def _api_overlay(home=None, env=None):
    env = _absolute_env(env)
    home = _absolute_home(home)
    if env is None and home is None:
        return None
    overlay = merge_env({}, env) if env is not None else {}
    if home is not None:
        overlay = merge_env(overlay, {'LITEORCHE_HOME': str(rt.runtime_root(home=home))})
    return overlay


def _api_opts(home=None, env=None):
    env = _absolute_env(env)
    home = _absolute_home(home)
    if env is None:
        return home, None
    merged = merge_env(os.environ, env)
    if home is not None:
        merged = merge_env(merged, {'LITEORCHE_HOME': str(rt.runtime_root(home=home))})
    return home, merged


def _opts(home=None, env=None):
    opts = {}
    if home is not None:
        opts['home'] = home
    if env is not None:
        opts['env'] = env
    return opts


def _run_opts(home=None, env=None, process_env=None):
    opts = _opts(home, env)
    if process_env is not None:
        opts['process_env'] = process_env
    return opts


def _wait_code(result):
    if result['timed_out']:
        return 124
    return 0 if result['status'] == rt.COMPLETED else 1


def _wait_error(result):
    code = _wait_code(result)
    if not code:
        return None
    if result['timed_out']:
        return ApiTimeoutError('Timed out waiting for worker', result=result)
    if result['status'] in (rt.FAILED, rt.CANCELLED, rt.CRASHED):
        message = 'Worker ended with status ' + result['status']
        if result.get('error'):
            message += ': ' + result['error']
        return WorkerFailedError(message, result=result)
    if result['pending']:
        return ApprovalRequiredError('Worker is waiting for approval', result=result)
    if result.submitted:
        return LiteOrcheError(
            'Approval response already submitted; wait again for the worker',
            code='approval_submitted', exit_code=1, result=result)
    return LiteOrcheError(
        'No approval request is available; wait again for the worker',
        code='approval_unavailable', exit_code=1, result=result)


def parse_iso_utc(ts):
    s = ts.replace("Z", "+00:00")
    s = re.sub(r"\.(\d+)", lambda m: "." + m.group(1)[:6].ljust(6, "0"), s)
    return datetime.datetime.fromisoformat(s)


def build_ask_prompt(question):
    return (
        "You are a read-only investigator. Do NOT edit, create, or delete any files.\n"
        f"Question: {question.strip()}\n\n"
        "Rules:\n"
        "- Inspect files directly as needed. Never modify the repository.\n"
        "- Support every factual claim with file:line evidence.\n"
        "- Keep the answer concise (<= 15 lines).\n"
        "- End with exactly one line: Unverified: <items you could not verify, or none>\n"
    )


def build_ask_followup_prompt(message, resumed=True):
    continuation = ("Continue in this same session; your earlier answer is kept."
                    if resumed else
                    "The earlier worker finished and cannot be resumed; its work is in the "
                    "current files. Check them and continue from there.")
    return (
        "You are a read-only investigator. Do NOT edit, create, or delete any files.\n"
        f"{continuation}\n"
        "New instruction (it overrides earlier instructions where they differ):\n"
        f"{message.strip()}\n\n"
        "Rules:\n"
        "- Inspect files directly as needed. Never modify the repository.\n"
        "- Support every factual claim with file:line evidence.\n"
        "- Keep the answer concise (<= 15 lines).\n"
        "- End with exactly one line: Unverified: <items you could not verify, or none>\n"
    )


class Inspection(dict):
    # For the text CLI only: a newer reading to show in place of this one.
    shown = None
    # With nothing pending: whether a response was recorded or consumed.
    submitted = False


# Result fields that name things. Redacting them would break what they point to.
_IDENTIFIER_KEYS = frozenset("""
    run_id step_id worker_id agent_id attempt_id request_id approved_attempt_id
    approved_request_id impl_worker_id impl_attempt_id review_worker_id review_attempt_id
    fix_worker_id fix_attempt_id rereview_worker_id rereview_attempt_id state state_path
    plan plan_path log logs dir events path worktree_path repo_root worktree_root branch
    branch_prefix base_sha tree_sha commit_sha commits status stop_reason outcome
    verify_outcome review_status review_outcome role phase track scope decision provider
    review_provider title steps worktree_root predicted_tree_sha
    changed changed_files fix_changed tests_changed paths conflict_files files allow
    env_keys merged_steps cleaned_steps already_merged_steps all_merged_steps
    already_cleaned_steps all_cleaned_steps drift
""".split())

# Fields saved by text mode after shortening by characters or lines.
_SHORTENED_FIELDS = frozenset(('error', 'reply_summary'))
# Fields that can show a saved reply-validation reason.
_REASON_FIELDS = _SHORTENED_FIELDS | frozenset(('reason',))


def _is_name(value):
    if isinstance(value, list):
        return all(isinstance(item, str) for item in value)
    return isinstance(value, str)


_REASON_OPEN = "invalid status '"


def _is_reply_check_reason(value, sid=None):
    if value.startswith(_REASON_OPEN):
        return True
    if sid:
        for kind in ('worker', 'review', 'fix', 're-review'):
            if value.startswith(f"{sid} invalid {kind} reply: {_REASON_OPEN}"):
                return True
    return False


def _hide_saved_reason(value, sid=None):
    """Hide quoted worker text in a saved reply-check reason, up to its end."""
    if not isinstance(value, str) or not _is_reply_check_reason(value, sid):
        return value
    start = value.find(_REASON_OPEN)
    quote_start = start + len(_REASON_OPEN)
    line_end = value.find('\n', quote_start)
    if line_end < 0:
        line_end = len(value)
    close = value.rfind("'", quote_start, line_end)
    if close >= 0 and not value[close + 1:line_end].strip(' \t\r.,;:)'):
        end = close + 1
    else:
        end = line_end
    return value[:start] + "invalid status '[REDACTED]'" + value[end:]


def _redact_result(value, secrets):
    """Hide secrets in a result's free text, leaving identifiers usable."""
    if not secrets:
        return value
    if isinstance(value, list):
        return [_redact_result(item, secrets) for item in value]
    if not isinstance(value, dict):
        return _redact(value, secrets)
    out = {}
    for key, item in value.items():
        if key == 'request':  # Free-form tool data, whatever its keys are called.
            out[key] = _redact(item, secrets)
        elif key == 'logs' or (key in _IDENTIFIER_KEYS and _is_name(item)):
            out[key] = item
        elif key in _REASON_FIELDS:
            out[key] = _redact(item, secrets, mask_trailing=True)
        else:
            out[key] = _redact_result(item, secrets)
    return out


def _clipped(text, limit, secrets):
    """Saved text may be shortened; mask any trailing secret prefix."""
    return _redact(text, secrets, mask_trailing=True)


def _redact_error(error, secrets):
    if secrets and isinstance(error, LiteOrcheError):
        error.message = _redact(error.message, secrets, mask_trailing=True)
        error.args = (error.message,)
        if error.result is not None:
            error.result = _redact_inspection(error.result, secrets)
        inspection = getattr(error, 'inspection', None)
        if inspection is not None:
            error.inspection = _redact_inspection(inspection, secrets)
    return error


def _redact_inspection(result, secrets):
    if not secrets or result is None:
        return result
    if isinstance(result, Inspection):
        out = Inspection(_redact_result(dict(result), secrets))
        out.shown = _redact_inspection(result.shown, secrets)
        out.submitted = result.submitted
        return out
    return _redact_result(result, secrets)


def _secrets(*envs):
    """Secret values of the given environments after outer line breaks are removed."""
    forms = set()
    for env in envs:
        for value in _secret_values(env):
            core = value.strip('\r\n')
            if len(core.strip()) < 4:
                continue
            forms.add(core)
            stripped = core.strip()
            if len(stripped) >= 4:
                forms.add(stripped)
    forms.discard('')
    return sorted(forms, key=len, reverse=True)


def _merge_secrets(*lists):
    values = set()
    for items in lists:
        values.update(items)
    return sorted(values, key=len, reverse=True)


def _saved_envs(worker_dir):
    """Explicit env values saved with every attempt of one worker."""
    envs = []
    for path in Path(worker_dir).glob('launch-*.json'):
        try:
            envs.append(json.loads(path.read_text(encoding='utf-8')).get('env'))
        except (OSError, ValueError, AttributeError):
            continue
    return envs


def _worker_secrets(store):
    return _secrets(*_saved_envs(store.worker_dir))


def _context_tokens(state):
    tokens = state.get('usage') or {}
    ctx = sum(tokens.get(k) or 0 for k in ('input_tokens', 'cached_tokens', 'output_tokens'))
    return ctx if tokens else None


def _idle_sec(state):
    updated = state.get('updated_at')
    now = datetime.datetime.now(datetime.timezone.utc)
    return int((now - parse_iso_utc(updated)).total_seconds()) if updated else 9999


def _optional(func, state):
    try:
        return func(state)
    except Exception:
        return None


def _summarize(worker_id, state, strict):
    """Summarize a state. Unless strict, unreadable statistics become None."""
    read = (lambda func: func(state)) if strict else (lambda func: _optional(func, state))
    return Inspection(worker_id=worker_id, status=state['status'],
                      attempt_id=state.get('attempt_id'), request_id=None,
                      context_tokens=read(_context_tokens), idle_sec=read(_idle_sec),
                      pending=None)


def _describe(worker_id, store, state, *, strict=True):
    result = _summarize(worker_id, state, strict)
    result['error'] = state.get('error') or ''
    if state['status'] in engine.INPUT:
        try:
            pending = engine.pending_permission(store, state)
            if not engine.answered(store, pending):
                result['pending'] = pending
                result['request_id'] = pending.get('request_id')
            else:
                result.submitted = engine.submitted(store, state)
        except Exception as exc:
            exc.inspection = result
            raise
    return result


def _without_request(worker_id, store, state):
    result = _summarize(worker_id, state, strict=False)
    if state['status'] in engine.INPUT:
        result.submitted = bool(_optional(lambda s: engine.submitted(store, s), state))
    return result


def inspect(worker_id, *, home=None, env=None, redact_output=True):
    store = None
    call_env = env
    try:
        home, env = _api_opts(home, env)
        store = engine.lookup(worker_id, **_opts(home, env))
        for _ in range(3):
            state = engine.current(store, {})
            result = _describe(worker_id, store, state)
            if state['status'] not in engine.INPUT:
                break
            # Read again if the worker moved on while its request was being read.
            latest = store.read_state()
            if all(latest.get(key) == state.get(key)
                   for key in ('status', 'attempt_id', 'permission_request_id')):
                break
        else:
            # Still changing: report the newest state rather than a stale request.
            result = _without_request(worker_id, store, latest)
        if not redact_output:
            return result
        secrets = _merge_secrets(_worker_secrets(store), _secrets(call_env))
        return _redact_inspection(result, secrets)
    except LiteOrcheError:
        raise
    except Exception as exc:
        error = _api_error(exc)
        if store is not None and redact_output:
            error = _redact_error(
                error, _merge_secrets(_worker_secrets(store), _secrets(call_env)))
        raise error from exc


def wait(worker_id, timeout=540, *, waiter=wait_worker, home=None, env=None,
         redact_output=True):
    _require_number('timeout', timeout)
    store = None
    call_env = env
    try:
        home, env = _api_opts(home, env)
        store = engine.lookup(worker_id, **_opts(home, env))
        timed_out = False
        try:
            state = waiter(store, timeout)
        except TimeoutError:
            timed_out = True
        if not timed_out and state['status'] == rt.COMPLETED:
            result = _describe(worker_id, store, state, strict=False)
        else:
            result = inspect(worker_id, home=home, env=env, redact_output=False)
            if not timed_out and result['status'] in (rt.STARTING, rt.RUNNING, rt.COMPLETED):
                # The approval wait was answered before the re-read. Report what was
                # waited for, so the outcome matches it; the caller waits again.
                newer, result = result, _without_request(worker_id, store, state)
                result.shown = newer
        result['timed_out'] = timed_out
        if redact_output:
            secrets = _merge_secrets(_worker_secrets(store), _secrets(call_env))
            result = _redact_inspection(result, secrets)
    except LiteOrcheError as exc:
        if store is not None and redact_output:
            _redact_error(
                exc, _merge_secrets(_worker_secrets(store), _secrets(call_env)))
        raise
    except Exception as exc:
        error = _api_error(exc)
        if store is not None and redact_output:
            error = _redact_error(
                error, _merge_secrets(_worker_secrets(store), _secrets(call_env)))
        raise error from exc
    error = _wait_error(result)
    if error is not None:
        raise error
    return result


def _question_title(question, env):
    """First line of a question, for the ``watch`` screen only."""
    text = _redact(question, _secrets(os.environ, env or {}))
    return next((line.strip() for line in text.splitlines() if line.strip()), '')[:80]


def ask(question=None, provider=None, *args, run_id=None, thinking=None, cwd=None,
        timeout=180, env=None, home=None, waiter=wait_worker, redact_output=True, max_usage=None):
    if args:
        if len(args) != 1 or run_id is not None:
            raise InvalidRequestError('invalid ask arguments')
        run_id, question = question, args[0]
    if provider is None:
        raise InvalidRequestError('ask requires provider')
    if question is None:
        raise InvalidRequestError('ask requires question')
    _require_number('timeout', timeout)
    try:
        worker_env = _api_overlay(home, env)
        ask_secrets = _secrets(worker_env) if redact_output else []
        home, env = _api_opts(home, env)
        if cwd is not None:
            cwd = os.fspath(cwd)
        if not question.strip():
            raise ValueError('empty question')
        if run_id is None:
            run_id = f"r{datetime.datetime.now():%Y%m%d%H%M%S}-{secrets.token_hex(2)}"
        row = {}
        guard = engine.launch_guard(home=home, env=env, max_usage=max_usage)
        guard(provider, cwd)
        spec = dict(cmd='ask', provider=provider, thinking=thinking, cwd=cwd, read_only=True,
                    phase='ask', step_title=_question_title(question, worker_env))
        dispatch_opts = {}
        if home is not None:
            dispatch_opts['home'] = home
        if worker_env is not None:
            dispatch_opts['env'] = worker_env
        if env is not None:
            dispatch_opts['runtime_env'] = env
        deadline = time.monotonic() + timeout
        try:
            with engine.file_lock('steer-owner-' + run_id):
                worker = engine.dispatch(run_id, spec, build_ask_prompt(question), row,
                                         lambda: None, **dispatch_opts)
                remaining = timeout
                while True:
                    result = wait(worker, remaining, waiter=waiter, home=home, env=env,
                                  redact_output=False)
                    if result['status'] != rt.COMPLETED:
                        break
                    store = rt.WorkerStore(None, run_id, worker, home=home, env=env)
                    state = store.read_state()
                    attempt = state.get('attempt_id')
                    record = steer.claim_followup(store, attempt) if attempt else None
                    if not record:
                        break
                    resumed = steer.can_resume(state, store.root)
                    prompt = build_ask_followup_prompt(record['message'], resumed=resumed)
                    previous_worker = worker
                    spec = {} if resumed else dict(
                        engine.config(store, state.get('attempt_id'))['spec'])
                    try:
                        guard(provider, cwd)
                        engine.dispatch(run_id, spec, prompt, row, lambda: None,
                                        reuse=worker if resumed else None, **dispatch_opts)
                    except Exception as exc:
                        steer.refuse_followup(
                            store, record, 'The worker could not continue: ' + str(exc))
                        break
                    worker = row.get('worker_id') or worker
                    if not resumed and worker != previous_worker:
                        engine.archive_quietly(previous_worker, **_opts(home, env))
                    steer.deliver_followup(store, record, row.get('attempt_id'))
                    remaining = max(0.001, deadline - time.monotonic())
            result['run_id'] = run_id
            result['reply'] = None
            if result['status'] == rt.COMPLETED:
                result['reply'] = engine.extract_reply(
                    worker, **_opts(home, env))
                engine.archive_quietly(worker, **_opts(home, env))
                if not result['reply'].strip():
                    raise LiteOrcheError('ask: empty reply', code='empty_reply',
                                         exit_code=1, result=result)
            return _redact_inspection(result, ask_secrets)
        except LiteOrcheError as exc:
            try:
                store = rt.WorkerStore(None, run_id, row.get('worker_id'), home=home, env=env)
                state = store.read_state()
                steer.refuse_queued(store, state.get('attempt_id'),
                                    'ask ended before the instruction could be followed up.')
            except Exception:
                pass
            if isinstance(exc.result, dict):
                exc.result.setdefault('run_id', run_id)
                exc.result.setdefault('reply', None)
            _redact_error(exc, ask_secrets)
            raise
        except Exception as exc:
            result = None
            if row.get('worker_id'):
                result = {'worker_id': row['worker_id']}
            raise _redact_error(_api_error(exc, result), ask_secrets) from exc
    except LiteOrcheError:
        raise
    except Exception as exc:
        raise _api_error(exc) from exc


_DEFAULT_ROUNDS = object()


def debate(question, participants, *, run_id=None, thinking=None, cwd=None, timeout=180,
           rounds=_DEFAULT_ROUNDS, env=None, home=None, waiter=wait_worker, redact_output=True,
           max_usage=None):
    from ._debate import debate as _debate
    return _debate(question, participants, run_id=run_id, thinking=thinking, cwd=cwd,
                   timeout=timeout, rounds=rounds, env=env, home=home, waiter=waiter,
                   redact_output=redact_output, max_usage=max_usage)


def reply(worker_id, tail=20, expect='', kind='', *, home=None, env=None):
    if kind not in ('', 'impl', 'review'):
        raise InvalidRequestError("kind must be '', 'impl' or 'review'")
    call_env = env
    secrets = []
    try:
        home, env = _api_opts(home, env)
        store = engine.lookup(worker_id, **_opts(home, env))
        secrets = _merge_secrets(_worker_secrets(store), _secrets(call_env))
        opts = _opts(home, env)
        if secrets:
            opts['scrub'] = lambda value, reason=False: _redact(value, secrets)
        text, ok, reason = engine.reply_result(worker_id, tail, expect, kind, **opts)
        shown_reason = (_redact(reason, secrets, mask_trailing=True)
                        if secrets else reason)
        result = dict(worker_id=worker_id, reply=_redact(text, secrets) if secrets else text,
                      valid=ok if expect else None, reason=shown_reason)
    except LiteOrcheError as exc:
        if secrets:
            _redact_error(exc, secrets)
        raise
    except Exception as exc:
        error = _api_error(exc)
        if secrets:
            error = _redact_error(error, secrets)
        raise error from exc
    if expect and not ok:
        raise InvalidRequestError(
            f"reply validation failed ({result['reason']}).",
            code='reply_invalid', exit_code=2, result=result)
    return result


def approve(worker_id, attempt_id, request_id, decision, sandbox=None, *, out=None,
            home=None, env=None, redact_output=True):
    if decision not in ('allow', 'deny'):
        raise InvalidRequestError("decision must be 'allow' or 'deny'")
    if sandbox not in (None, 'read-only', 'workspace-write'):
        raise InvalidRequestError("sandbox must be 'read-only' or 'workspace-write'")
    try:
        worker_env = _api_overlay(home, env)
        home, env = _api_opts(home, env)
        store = engine.lookup(worker_id, **_opts(home, env))
        messages = []
        approve_opts = {}
        if worker_env is not None:
            approve_opts['env'] = worker_env
        if home is not None:
            approve_opts['home'] = home
        if env is not None:
            approve_opts['runtime_env'] = env
        secrets = (_secrets(worker_env, *_saved_envs(store.worker_dir))
                   if redact_output else [])
        if secrets:
            approve_opts['scrub'] = lambda value, reason=False: _redact(value, secrets)
        sink = messages.append if out is None else _redacting_sink(out, secrets)
        try:
            engine.approve(store, attempt_id, request_id, decision, sandbox,
                           out=sink, **approve_opts)
        except Exception as exc:
            raise _redact_error(_api_error(exc), secrets) from exc
        messages = [_redact(item, secrets) for item in messages] if secrets else messages
        result = dict(worker_id=worker_id, decision=decision,
                      approved_attempt_id=attempt_id, approved_request_id=request_id,
                      status=None, attempt_id=None, pending=None, messages=messages)
        try:
            latest = _describe(worker_id, store, store.read_state(), strict=False)
            result.update(status=latest['status'], attempt_id=latest['attempt_id'],
                          pending=latest['pending'])
        except Exception:
            # The decision is already recorded; a failed status read must not report it as failed.
            pass
        return _redact_result(result, secrets)
    except LiteOrcheError:
        raise
    except Exception as exc:
        raise _api_error(exc) from exc


def cancel(worker_id, *, canceller=cancel_worker, home=None, env=None):
    try:
        home, env = _api_opts(home, env)
        store = engine.lookup(worker_id, **_opts(home, env))
        with engine.acquire_lock(store.worker_dir / 'dispatch.lock'):
            state = store.read_state()
            if state['status'] == rt.RETRY_WITH_APPROVAL:
                store.write_state(dict(state, status=rt.CANCELLED))
            else:
                canceller(store)
            return dict(worker_id=worker_id, status=store.read_state()['status'])
    except LiteOrcheError:
        raise
    except Exception as exc:
        raise _api_error(exc) from exc


def _path_str(path):
    try:
        return str(Path(path))
    except Exception:
        return ''


def _worker_logs(run_id, worker_id, home=None, env=None):
    if not worker_id:
        return None
    try:
        root = (rt.runtime_root(home=home, env=env) / 'runs' / rt._component(run_id)
                / 'workers' / rt._component(worker_id))
    except (OSError, ValueError):
        return None
    return {'dir': str(root), 'state': str(root / 'state.json'),
            'events': str(root / 'events.jsonl')}


def _pending_info(run_id, row, home=None, env=None):
    worker = row.get('worker_id') or row.get('agent_id')
    if not worker or row.get('status') != 'NEEDS_INPUT':
        return None
    try:
        store = engine.lookup(worker, run_id, **_opts(home, env))
        state = store.read_state()
        if state.get('status') not in engine.INPUT:
            return None
        return _describe(worker, store, state, strict=False).get('pending')
    except Exception:
        return None


def _log_path(state_path):
    try:
        path = Path(state_path)
        return str(path.with_name(path.name + '.log'))
    except Exception:
        return ''


def _row_workers(row):
    row = row or {}
    attempts = (row.get('attempts') or []) if row.get('max_rounds') else []
    return {value for source in [row, *row.get('past_fixes', []), *attempts]
            for key, value in source.items()
            if isinstance(value, str) and key.endswith(('worker_id', 'agent_id')) and value}


def _worker_envs(run, workers):
    envs = []
    for worker in workers:
        try:
            envs.extend(_saved_envs(
                rt.runtime_root(home=getattr(run, 'home', None), env=getattr(run, 'env', None))
                / 'runs' / rt._component(run.run_id) / 'workers' / rt._component(worker)))
        except (OSError, ValueError, TypeError):
            continue
    return envs


def _run_secrets(run):
    """Secrets of the plan, this call and every worker the run state names."""
    envs = [step.get('env') for step in (getattr(run, 'steps', None) or [])
            if isinstance(step, dict)]
    envs.append(getattr(run, 'process_env', None))
    state = getattr(run, 'state', None)
    rows = state.get('steps') if isinstance(state, dict) else None
    workers = {value for row in (rows or {}).values() if isinstance(row, dict)
               for value in _row_workers(row)}
    envs.extend(_worker_envs(run, workers))
    return _secrets(*envs)


def _step_secrets(run, sid, row):
    """Secrets known for one step: its env, this call's env and its workers."""
    envs = [step.get('env') for step in (getattr(run, 'steps', None) or [])
            if isinstance(step, dict) and step.get('step_id') == sid]
    envs.append(getattr(run, 'process_env', None))
    envs.extend(_worker_envs(run, _row_workers(row)))
    return _secrets(*envs)


class _RedactingStream:
    def __init__(self, stream, secrets):
        self.stream = stream
        self.secrets = secrets

    def write(self, text):
        return self.stream.write(_redact(text, self.secrets))

    def flush(self):
        return self.stream.flush()

    def __getattr__(self, name):
        return getattr(self.stream, name)


def _redacting_sink(out, secrets):
    if out is None or not secrets:
        return out
    if hasattr(out, 'write'):
        return _RedactingStream(out, secrets)
    if callable(out):
        return lambda text: out(_redact(text, secrets))
    return out


def _scrub_output(run_obj, redact_output):
    """Have the run hide secrets in its output, before it shortens anything.

    Returns a function giving the secrets known at the time it is called.
    """
    if not redact_output:
        return lambda: []

    def scrub(value, mask_trailing=False, reason=False):
        secrets = _run_secrets(run_obj)
        if not secrets:
            return value
        return _redact(value, secrets, mask_trailing=mask_trailing)

    def reason_scrub(sid, row, value):
        if not _step_secrets(run_obj, sid, row):
            return value
        return _hide_saved_reason(value, sid)

    run_obj.scrub = scrub
    run_obj.reason_scrub = reason_scrub
    return lambda: _run_secrets(run_obj)


def _raise_run_failure(command, rc, result, run_obj, secrets):
    cause = getattr(run_obj, '_step_cause', None)
    detail = result.get('error') or '%s exited with %s' % (command, rc)
    status = result.get('status')
    pending = any(step.get('pending') for step in result.get('steps', ()))
    if status != 'needs_input' and not (status == 'limit' and pending):
        raw = engine.RunError(detail, code=rc)
        raise _redact_error(_api_error(raw, result), secrets) from cause
    # Same distinction as wait: a request already answered or closed is not waiting.
    code = 'waiting_for_approval'
    if not pending:
        for step in result['steps']:
            if step['status'] != 'NEEDS_INPUT':
                continue
            try:
                store = engine.lookup(step['worker_id'], result['run_id'],
                                      **_opts(run_obj.home, run_obj.env))
                submitted = engine.submitted(store, store.read_state())
            except (OSError, ValueError, KeyError):
                continue  # Nothing known about this worker's request.
            code = 'approval_submitted' if submitted else 'approval_unavailable'
            if submitted:
                break
    error_type = ApprovalRequiredError if code == 'waiting_for_approval' else LiteOrcheError
    raise _redact_error(error_type(detail, code=code, exit_code=rc, result=result), secrets) from cause


def _phase_worker_attempt(row, role):
    if role == 'impl':
        worker = row.get('impl_worker_id') or row.get('agent_id')
        attempt = row.get('impl_attempt_id')
        later = any(row.get(key) for key in ('review_agent_id', 'fix_agent_id', 'rereview_agent_id',
                                             'child_agent_id'))
        if not worker and not later:
            worker = row.get('worker_id')
        if not attempt and not later:
            attempt = row.get('attempt_id')
        return worker or '', attempt or ''
    agent_key = role + '_agent_id'
    worker = row.get(role + '_worker_id') or row.get(agent_key) or ''
    attempt = row.get(role + '_attempt_id') or ''
    return worker, attempt


def _run_workers(run_id, row, home=None, env=None):
    workers = []
    if row.get('max_rounds'):
        attempts = (row.get('attempts') or []) + row.get('child_work', {}).get('attempts', [])
        return [dict(role=item['phase'], worker_id=item['worker_id'], attempt_id=item['attempt_id'],
                     logs=_worker_logs(run_id, item['worker_id'], home=home, env=env))
                for item in attempts]
    roles = [('impl', row), ('review', row)]
    for cycle in [*row.get('past_fixes', []), row]:
        roles.extend([('fix', cycle), ('rereview', cycle)])
    for role, source in roles:
        worker, attempt = _phase_worker_attempt(source, role)
        if not worker:
            continue
        workers.append({'role': role, 'worker_id': worker,
                        'attempt_id': attempt,
                        'logs': _worker_logs(run_id, worker, home=home, env=env)})
    return workers


def _run_step_result(run, sid, cfg, row, state):
    run_id = state.get('run_id') or getattr(run, 'run_id', '')
    home = getattr(run, 'home', None)
    env = getattr(run, 'env', None)
    impl_worker, impl_attempt = _phase_worker_attempt(row, 'impl')
    worker = row.get('worker_id') or row.get('agent_id') or impl_worker or ''
    pending = _pending_info(run_id, row, home=home, env=env)
    full_errors = getattr(run, 'full_errors', {}) or {}
    verify_outputs = getattr(run, 'verify_outputs', {}) or {}
    changed = list(row.get('changed') or [])
    verify_rc = row.get('verify_rc')
    review_status = row.get('review_status') or ''
    step = {
        'step_id': sid,
        'title': cfg.get('title', ''),
        'status': row.get('status', ''),
        'phase': row.get('paused_phase') or row.get('phase', ''),
        'worker_id': worker,
        'agent_id': row.get('agent_id') or impl_worker or worker,
        'attempt_id': row.get('attempt_id') or (pending or {}).get('attempt_id') or impl_attempt,
        'changed': changed,
        'changed_files': changed,
        'fix_changed': list(row.get('fix_changed') or []),
        'tests_changed': list(row.get('tests_changed') or []),
        'verify_rc': verify_rc,
        'verify_outcome': None if verify_rc is None else ('pass' if verify_rc == 0 else 'fail'),
        'verify_output': verify_outputs.get(sid, ''),
        'review_status': review_status,
        'review_outcome': review_status,
        'review_reply': row.get('review_reply') or '',
        'rereview_reply': row.get('rereview_reply') or '',
        'error': full_errors.get(sid) or row.get('error') or '',
        'logs': _worker_logs(run_id, worker, home=home, env=env),
        'impl_worker_id': impl_worker,
        'impl_attempt_id': impl_attempt,
        'review_worker_id': row.get('review_worker_id') or row.get('review_agent_id') or '',
        'review_attempt_id': row.get('review_attempt_id') or '',
        'fix_worker_id': row.get('fix_worker_id') or row.get('fix_agent_id') or '',
        'fix_attempt_id': row.get('fix_attempt_id') or '',
        'rereview_worker_id': row.get('rereview_worker_id') or row.get('rereview_agent_id') or '',
        'rereview_attempt_id': row.get('rereview_attempt_id') or '',
        'workers': _run_workers(run_id, row, home=home, env=env),
    }
    if pending:
        step['pending'] = pending
        step['request_id'] = pending.get('request_id', '')
    else:
        step['request_id'] = ''
    return step


def _sanitize_saved_reasons(run, steps, current_errors, rows, secrets):
    """Hide saved reply-check reasons for steps that know secrets."""
    if not secrets:
        return
    for step in steps:
        sid = step.get('step_id')
        if current_errors.get(sid):
            continue
        row = rows.get(sid) or {}
        if not row.get('error') or not _step_secrets(run, sid, row):
            continue
        step['error'] = _hide_saved_reason(step.get('error') or '', sid)


def _run_result(run, secrets=None):
    state = getattr(run, 'state', None)
    if not isinstance(state, dict):
        return {}
    run_id = state.get('run_id') or getattr(run, 'run_id', '')
    cfg_list = [s for s in (getattr(run, 'steps', None) or []) if isinstance(s, dict)]
    by_id = {s.get('step_id'): s for s in cfg_list}
    rows = state.get('steps') if isinstance(state.get('steps'), dict) else {}
    order = [s.get('step_id') for s in cfg_list]
    order += [sid for sid in rows if sid not in by_id]
    steps = [_run_step_result(run, sid, by_id.get(sid, {}), rows.get(sid) or {}, state)
             for sid in order]
    full_errors = getattr(run, 'full_errors', {}) or {}
    _sanitize_saved_reasons(run, steps, full_errors, rows, secrets)
    stop_reason = state.get('stop_reason') or ''
    if not stop_reason:
        stop_reason = 'completed' if state.get('finished') else 'unknown'
    state_path = getattr(run, 'state_path', '')
    detail = getattr(run, 'failure_detail', '') or ''
    result = {
        'run_id': run_id,
        'state': _path_str(state_path),
        'state_path': _path_str(state_path),
        'plan': _path_str(getattr(run, 'plan_path', '')),
        'plan_path': _path_str(getattr(run, 'plan_path', '')),
        'status': stop_reason,
        'stop_reason': stop_reason,
        'finished': bool(state.get('finished')),
        'steps': steps,
        'workers': list(steps),
        'error': detail,
        'output': getattr(run, 'last_output', '') or '',
        'log': _log_path(state_path),
        'notify_error': state.get('notify_error') or '',
        'stats': {sid: (rows.get(sid) or {}).get('stats') for sid in order},
    }
    return result


def _run_dry_result(run):
    steps = []
    for step in (getattr(run, 'steps', None) or []):
        if not isinstance(step, dict):
            continue
        env = step.get('env')
        steps.append({
            'step_id': step.get('step_id'),
            'title': step.get('title'),
            'provider': step.get('provider'),
            'thinking': step.get('thinking'),
            'mode': step.get('mode'),
            'allow': list(step.get('allow') or []),
            'verify_cmd': step.get('verify_cmd'),
            'review': bool(step.get('review')),
            'review_provider': step.get('review_provider'),
            'checkpoint': bool(step.get('checkpoint')),
            'no_commit': bool(step.get('no_commit', True)),
            'require_change': bool(step.get('require_change')),
            'timeout': step.get('timeout'),
            'env_keys': sorted(env) if isinstance(env, dict) else [],
        })
    state_path = getattr(run, 'state_path', '')
    return {
        'run_id': getattr(run, 'run_id', ''),
        'state': _path_str(state_path),
        'state_path': _path_str(state_path),
        'plan': _path_str(getattr(run, 'plan_path', '')),
        'plan_path': _path_str(getattr(run, 'plan_path', '')),
        'status': 'dry_run',
        'dry_run': True,
        'steps': steps,
    }


def run(plan, state, run_id=None, *, dry_run=False, notify_agent=None, out=None,
        redact_output=True, home=None, env=None, _validate_run_id=True):
    _require_bool('dry_run', dry_run)
    call_env = env
    call_secrets = []
    try:
        _require_run_id(run_id, _validate_run_id)
        process_env = _api_overlay(home, env)
        home, env = _api_opts(home, env)
        call_secrets = _secrets(call_env)
        state_path = Path(state).resolve()
        run_opts = _run_opts(home, env, process_env)
        if dry_run:
            run_obj = engine.Run(plan, state, run_id, **run_opts)
            hidden = _scrub_output(run_obj, redact_output)
            text = run_obj.dry_run()
            if isinstance(text, str) and out is not None:
                engine._emit(out, text)
            return _redact_result(_run_dry_result(run_obj), hidden())
        lock_key = "run-" + hashlib.sha256(str(state_path).encode()).hexdigest()
        with engine.file_lock(lock_key):
            run_obj = engine.Run(plan, state, run_id, **run_opts)
            hidden = _scrub_output(run_obj, redact_output)
            try:
                rc = run_obj.execute(notify_agent, out=out)
            except GitError as exc:
                secrets = hidden()
                result = _redact_result(_run_result(run_obj, secrets), secrets)
                raise _redact_error(_api_error(exc, result), secrets) from exc
            except LiteOrcheError as exc:
                _redact_error(exc, hidden())
                raise
            except Exception as exc:
                secrets = hidden()
                result = _redact_result(_run_result(run_obj, secrets), secrets)
                raise _redact_error(_api_error(exc, result), secrets) from exc
            secrets = hidden()
            result = _redact_result(_run_result(run_obj, secrets), secrets)
        if rc:
            _raise_run_failure('run', rc, result, run_obj, secrets)
        return result
    except LiteOrcheError:
        raise
    except Exception as exc:
        error = _api_error(exc)
        if call_secrets:
            error = _redact_error(error, call_secrets)
        raise error from exc


def _parallel_step_result(run, step, row, state):
    if 'review_required' in row:
        item = _run_step_result(run, step['step_id'], step, row, state)
        if row.get('max_rounds'):
            item.update(round=row['round'], max_rounds=row['max_rounds'])
        item.update(branch=row.get('branch') or '', worktree_path=row.get('worktree_path') or '',
                    setup_done=bool(row.get('setup_done')), reply_summary=row.get('reply_summary') or '',
                    verify_output=row.get('verify_output') or '')
        return item
    run_id = state.get('run_id') or getattr(run, 'run_id', '')
    home = getattr(run, 'home', None)
    env = getattr(run, 'env', None)
    impl_worker, impl_attempt = _phase_worker_attempt(row, 'impl')
    worker = row.get('worker_id') or row.get('agent_id') or impl_worker or ''
    pending = _pending_info(run_id, row, home=home, env=env)
    errors = getattr(run, '_step_errors', {}) or {}
    changes = getattr(run, '_step_changes', {}) or {}
    pred = state.get('prediction') if isinstance(state.get('prediction'), dict) else {}
    records = pred.get('worktrees') if isinstance(pred.get('worktrees'), dict) else {}
    changed = list(changes.get(step['step_id']) or [])
    if not changed and isinstance(records.get(step['step_id']), dict):
        changed = list(records[step['step_id']].get('changed_files') or [])
    verify_rc = row.get('verify_rc')
    item = {
        'step_id': step['step_id'],
        'title': step.get('title', ''),
        'status': row.get('status', ''),
        'worker_id': worker,
        'agent_id': row.get('agent_id') or impl_worker or worker,
        'attempt_id': row.get('attempt_id') or (pending or {}).get('attempt_id') or impl_attempt,
        'impl_worker_id': impl_worker,
        'impl_attempt_id': impl_attempt,
        'branch': row.get('branch') or '',
        'worktree_path': row.get('worktree_path') or '',
        'changed': changed,
        'changed_files': changed,
        'verify_rc': verify_rc,
        'verify_outcome': None if verify_rc is None else ('pass' if verify_rc == 0 else 'fail'),
        'verify_output': row.get('verify_output') or '',
        'setup_done': bool(row.get('setup_done')),
        'reply_summary': row.get('reply_summary') or '',
        'error': errors.get(step['step_id']) or row.get('error') or '',
        'logs': _worker_logs(run_id, worker, home=home, env=env),
        'workers': ([{'role': 'impl', 'worker_id': impl_worker or worker,
                      'attempt_id': impl_attempt or row.get('attempt_id') or '',
                      'logs': _worker_logs(run_id, impl_worker or worker,
                                          home=home, env=env)}] if (impl_worker or worker) else []),
    }
    if pending:
        item['pending'] = pending
        item['request_id'] = pending.get('request_id', '')
    else:
        item['request_id'] = ''
    return item


def _parallel_result(run, rc=None, secrets=None):
    state = getattr(run, 'state', None)
    if not isinstance(state, dict):
        return {}
    run_id = state.get('run_id') or getattr(run, 'run_id', '')
    rows = state.get('steps') if isinstance(state.get('steps'), dict) else {}
    cfg_list = [s for s in (getattr(run, 'steps', None) or []) if isinstance(s, dict)]
    by_id = {s.get('step_id'): s for s in cfg_list}
    order = [s.get('step_id') for s in cfg_list]
    order += [sid for sid in rows if sid not in by_id]
    steps = [_parallel_step_result(run, by_id.get(sid, {'step_id': sid}), rows.get(sid) or {}, state)
             for sid in order]
    step_errors = getattr(run, '_step_errors', {}) or {}
    _sanitize_saved_reasons(run, steps, step_errors, rows, secrets)
    prediction_state = state.get('prediction')
    prediction_ok = isinstance(prediction_state, dict) and not prediction_state.get('error')
    if state.get('stop_reason') == 'limit':
        status = 'limit'
    elif rc == 124:
        status = 'timeout'
    elif rc == 0 and steps and all(s['status'] == 'DONE' for s in steps) and prediction_ok:
        status = 'completed'
    elif any(s['status'] == 'NEEDS_INPUT' for s in steps):
        status = 'needs_input'
    else:
        status = 'failed'
    state_path = getattr(run, 'state_path', '')
    detail = getattr(run, 'failure_detail', '') or ''
    if not detail:
        errors = [s['error'] for s in steps if s['error']]
        detail = errors[0] if errors else ''
    prediction = state.get('prediction') if isinstance(state.get('prediction'), dict) else {}
    records = prediction.get('worktrees') if isinstance(prediction.get('worktrees'), dict) else {}
    changes = getattr(run, '_step_changes', {}) or {}
    by_step = {s['step_id']: s for s in steps}
    worktrees = []
    for item in (state.get('worktrees') or []):
        if not isinstance(item, dict):
            continue
        entry = dict(item)
        sid = entry.get('step_id')
        rec = records.get(sid) if isinstance(records.get(sid), dict) else {}
        changed = list(changes.get(sid) or rec.get('changed_files') or [])
        entry['changed_files'] = changed
        entry['changed'] = changed
        entry['status'] = (by_step.get(sid) or {}).get('status', '')
        worktrees.append(entry)
    conflicts = list(prediction.get('conflicts') or [])
    result = {
        'run_id': run_id,
        'state': _path_str(state_path),
        'state_path': _path_str(state_path),
        'plan': _path_str(getattr(run, 'plan_path', '')),
        'plan_path': _path_str(getattr(run, 'plan_path', '')),
        'repo_root': state.get('repo_root') or _path_str(getattr(run, 'repo_root', '')),
        'base_sha': state.get('base_sha') or getattr(run, 'base_sha', ''),
        'max_parallel': state.get('max_parallel') or getattr(run, 'max_parallel', None),
        'status': status,
        'steps': steps,
        'workers': list(steps),
        'worktrees': worktrees,
        'prediction': state.get('prediction'),
        'conflicts': conflicts,
        'conflict_files': sorted({name for item in conflicts
                                  for name in (item.get('files') or [])}),
        'merged_steps': state.get('merged_steps') or [],
        'cleaned_steps': state.get('cleaned_steps') or [],
        'error': detail,
        'output': getattr(run, 'last_output', '') or '',
        'log': _log_path(state_path),
    }
    if state.get('merge_verify_cmd') is not None:
        result['merge_verify_cmd'] = state['merge_verify_cmd']
    if status == 'limit':
        result.update(stop_reason='limit', limit_reason=state.get('limit_reason', ''), finished=False)
    return result


def _parallel_dry_result(run):
    steps = []
    for step in (getattr(run, 'steps', None) or []):
        if not isinstance(step, dict):
            continue
        env = step.get('env')
        steps.append({
            'step_id': step.get('step_id'),
            'title': step.get('title'),
            'provider': step.get('provider'),
            'thinking': step.get('thinking'),
            'mode': step.get('mode'),
            'allow': list(step.get('allow') or []),
            'branch': run._planned_branch(step.get('step_id')),
            'setup_cmd': step.get('setup_cmd'),
            'verify_cmd': step.get('verify_cmd'),
            'timeout': step.get('timeout'),
            'no_commit': bool(step.get('no_commit', True)),
            'env_keys': sorted(env) if isinstance(env, dict) else [],
        })
        if step.get('review'):
            steps[-1].update(review=True, review_provider=step['review_provider'])
    state_path = getattr(run, 'state_path', '')
    result = {
        'run_id': getattr(run, 'run_id', ''),
        'state': _path_str(state_path),
        'state_path': _path_str(state_path),
        'plan': _path_str(getattr(run, 'plan_path', '')),
        'plan_path': _path_str(getattr(run, 'plan_path', '')),
        'repo_root': _path_str(getattr(run, 'repo_root', '')),
        'base_sha': getattr(run, 'base_sha', ''),
        'max_parallel': getattr(run, 'max_parallel', None),
        'branch_prefix': getattr(run, 'branch_prefix', ''),
        'worktree_root': _path_str(run.worktree_root) if getattr(run, 'worktree_root', None) else None,
        'status': 'dry_run',
        'dry_run': True,
        'steps': steps,
    }
    if run.state.get('merge_verify_cmd') is not None:
        result['merge_verify_cmd'] = run.state['merge_verify_cmd']
    return result


def run_parallel(plan, state, run_id=None, max_parallel=None, timeout=None, *,
                 dry_run=False, out=None, redact_output=True, home=None, env=None,
                 _validate_run_id=True):
    from . import parallel_run
    _require_bool('dry_run', dry_run)
    call_env = env
    call_secrets = []
    try:
        _require_run_id(run_id, _validate_run_id)
        process_env = _api_overlay(home, env)
        home, env = _api_opts(home, env)
        call_secrets = _secrets(call_env)
        run_opts = _run_opts(home, env, process_env)
        if dry_run:
            run_obj = engine.ParallelRun(plan, state, run_id, max_parallel, timeout,
                                         **run_opts)
            hidden = _scrub_output(run_obj, redact_output)
            text = run_obj.dry_run()
            if isinstance(text, str) and out is not None:
                engine._emit(out, text)
            return _redact_result(_parallel_dry_result(run_obj), hidden())
        with parallel_run._parallel_lock(state):
            run_obj = engine.ParallelRun(plan, state, run_id, max_parallel, timeout,
                                         **run_opts)
            hidden = _scrub_output(run_obj, redact_output)
            try:
                rc = run_obj.execute(timeout, out=out)
            except GitError as exc:
                secrets = hidden()
                result = _redact_result(_parallel_result(run_obj, secrets=secrets), secrets)
                raise _redact_error(_api_error(exc, result), secrets) from exc
            except LiteOrcheError as exc:
                _redact_error(exc, hidden())
                raise
            except Exception as exc:
                secrets = hidden()
                result = _redact_result(_parallel_result(run_obj, secrets=secrets), secrets)
                raise _redact_error(_api_error(exc, result), secrets) from exc
            secrets = hidden()
            result = _redact_result(_parallel_result(run_obj, rc, secrets), secrets)
        if rc:
            _raise_run_failure('run-parallel', rc, result, run_obj, secrets)
        return result
    except LiteOrcheError:
        raise
    except Exception as exc:
        error = _api_error(exc)
        if call_secrets:
            error = _redact_error(error, call_secrets)
        raise error from exc


def _merge_records(state):
    prediction = state.get('prediction') if isinstance(state.get('prediction'), dict) else {}
    records = {}
    if isinstance(prediction.get('worktrees'), dict):
        records.update(prediction['worktrees'])
    worktrees = state.get('worktrees') or []
    if isinstance(worktrees, list):
        for item in worktrees:
            if isinstance(item, dict) and item.get('step_id'):
                records.setdefault(item['step_id'], item)
    return prediction, records


def _changed_paths(items):
    paths = set()
    for item in items:
        for name in (item.get('changed_files') or []):
            paths.add(name)
    return sorted(paths)


def _merge_result(raw, state, prior_merged=None):
    prediction, records = _merge_records(state)
    merged_steps = list(raw.get('merged_steps') or [])
    prior_merged = list(prior_merged or [])
    all_merged = list(state.get('merged_steps') or [])
    applied = bool(raw.get('applied'))
    approved = bool(raw.get('approved'))
    drift = list(raw.get('drift') or [])
    fresh_conflicts = raw.get('conflicts')
    if isinstance(fresh_conflicts, list):
        conflicts = list(fresh_conflicts)
    else:
        conflicts = list(prediction.get('conflicts') or [])
    has_conflicts = raw.get('_fresh_has_conflicts')
    if not isinstance(has_conflicts, bool):
        has_conflicts = raw.get('has_conflicts')
    if not isinstance(has_conflicts, bool):
        has_conflicts = bool(conflicts) or bool(prediction.get('has_conflicts'))
    plan_items = [item for item in (raw.get('plan') or []) if isinstance(item, dict)]
    steps = []
    for item in plan_items:
        sid = item.get('step_id')
        rec = records.get(sid, {})
        changed = list(item.get('changed_files') or rec.get('changed_files') or [])
        if sid in merged_steps:
            outcome = 'merged'
        elif sid in drift:
            outcome = 'drift'
        elif not approved:
            outcome = 'dry_run'
        elif conflicts or drift:
            outcome = 'refused'
        else:
            outcome = 'not_applied'
        step = {
            'step_id': sid,
            'path': item.get('path') or rec.get('path') or '',
            'branch': item.get('branch') or rec.get('branch') or '',
            'changed': changed,
            'changed_files': changed,
            'tree_sha': item.get('tree_sha') or rec.get('tree_sha'),
            'outcome': outcome,
            'status': outcome,
            'merged': sid in merged_steps,
        }
        if outcome in ('drift', 'refused'):
            step['reason'] = ('Prediction drift or conflicts' if outcome == 'refused'
                              else 'Worktree changed since prediction')
        steps.append(step)
    result = dict(raw)
    result.pop('_fresh_has_conflicts', None)
    result.pop('_combined_has_conflicts', None)
    result.update({
        'applied': applied,
        'merged_steps': merged_steps,
        'already_merged_steps': prior_merged,
        'all_merged_steps': all_merged,
        'has_conflicts': has_conflicts,
        'worktrees': steps,
        'conflicts': conflicts,
        'conflict_files': sorted({name for item in conflicts
                                  for name in (item.get('files') or [])}),
        'commits': [raw['commit_sha']] if raw.get('commit_sha') else [],
        'paths': _changed_paths(steps),
        'refusals': [],
        'error': raw.get('error', ''),
    })
    return result


def _merge_failure_result(state, approve, message, *, selected=None, prior_merged=None,
                          exc=None, step_ids=None):
    if not isinstance(state, dict):
        return None
    prediction, records = _merge_records(state)
    prior_merged = list(prior_merged or [])
    all_merged = list(state.get('merged_steps') or [])
    merged_steps = [sid for sid in all_merged if sid not in prior_merged]
    if exc is not None and hasattr(exc, 'conflicts'):
        conflicts = list(getattr(exc, 'conflicts') or [])
        has_conflicts = bool(conflicts)
    else:
        conflicts = list(prediction.get('conflicts') or [])
        has_conflicts = bool(conflicts) or bool(prediction.get('has_conflicts'))
    drift = list(getattr(exc, 'drift', None) or [])
    dirty = bool(getattr(exc, 'dirty', False))
    if selected is not None:
        plan_items = [dict(item) for item in selected if isinstance(item, dict)]
    else:
        excluded = set(state.get('cleaned_steps') or []) | set(prior_merged)
        ids = (list(step_ids) if step_ids is not None
               else [sid for sid in records if sid not in excluded])
        plan_items = [dict(records.get(sid, {}), step_id=sid) for sid in ids]
    steps = []
    for item in plan_items:
        sid = item.get('step_id')
        changed = list(item.get('changed_files') or [])
        merged = sid in merged_steps
        step = {
            'step_id': sid,
            'path': item.get('path') or '',
            'branch': item.get('branch') or '',
            'changed': changed,
            'changed_files': changed,
            'tree_sha': item.get('tree_sha'),
            'outcome': 'merged' if merged else 'refused',
            'status': 'merged' if merged else 'refused',
            'merged': merged,
            'reason': '' if merged else message,
        }
        steps.append(step)
    return {
        'approved': bool(approve),
        'applied': bool(merged_steps),
        'drift': drift,
        'dirty': dirty,
        'plan': plan_items,
        'has_conflicts': has_conflicts,
        'worktrees': steps,
        'conflicts': conflicts,
        'conflict_files': sorted({name for item in conflicts
                                  for name in (item.get('files') or [])}),
        'commits': [],
        'paths': _changed_paths(steps),
        'refusals': [{'reason': message}],
        'merged_steps': merged_steps,
        'already_merged_steps': prior_merged,
        'all_merged_steps': all_merged,
        'error': message,
    }


def _normalize_step_ids(step_ids):
    if step_ids is None:
        return None
    if isinstance(step_ids, str):
        return [step_ids]
    if isinstance(step_ids, (list, tuple)) and all(isinstance(item, str) for item in step_ids):
        return list(step_ids)
    raise InvalidRequestError('step_ids must be a string or a sequence of strings')


def _require_number(name, value):
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise InvalidRequestError(name + ' must be a number')


def _require_bool(name, value):
    if type(value) is not bool:
        raise InvalidRequestError(name + ' must be a boolean')


def _require_run_id(run_id, strict):
    """Reject an unusable run ID before any state is written."""
    if run_id is not None and not isinstance(run_id, str):
        raise InvalidRequestError('run_id must be a string')
    # The text CLI keeps its original handling of odd IDs.
    if strict and run_id:
        rt._component(run_id)


def merge(state, *, approve=False, commit=False, step_ids=None, legacy=False, home=None,
          env=None, _require_preview=False):
    from . import parallel_run, worktrees as wt
    from .platform_compat import atomic_write_json
    _require_bool('approve', approve)
    _require_bool('commit', commit)
    step_ids = _normalize_step_ids(step_ids)
    state_path = None
    loaded = None
    selected = None
    prior_merged = []
    call_env = env
    call_secrets = []
    try:
        home, env = _api_opts(home, env)
        call_secrets = _secrets(call_env)
        core_home = rt.ScopedHome(home, env) if env is not None else home
        with parallel_run._parallel_lock(state):
            state_path, loaded = parallel_run._load_parallel_state(state)
            prior_merged = list(loaded.get('merged_steps') or [])
            process_env = None
            if loaded.get('merge_verify_cmd') is not None:
                process_env = _api_overlay(home, call_env)
                call_secrets = _secrets(os.environ, call_env)
            try:
                _, selected = wt._selection(loaded, step_ids, merging=True)
            except Exception:
                selected = None
            try:
                for item in selected or []:
                    sid = item['step_id']
                    row = loaded.get('steps', {}).get(sid, {})
                    if row.get('review_required') and (row.get('review_status') != 'pass'
                                                       or not row.get('verify_sha256')):
                        raise wt.WorktreeError(f'Only verified steps with a passed review can be merged: {sid}')
                raw = wt.merge_worktrees(
                    Path(loaded['repo_root']), loaded, approve=approve, commit=commit,
                    step_ids=step_ids, save=lambda: atomic_write_json(state_path, loaded),
                    **({'require_preview': True} if approve and _require_preview else {}),
                    **_opts(core_home, process_env),
                )
            except wt.WorktreeError as exc:
                if (approve and _require_preview and 'NEXT:' not in str(exc)
                        and loaded.get('merged_steps', []) == prior_merged):
                    exc.args = (f'{exc}. {wt.preview_next("merge")}',)
                result = _merge_failure_result(
                    loaded, approve, str(exc), selected=selected,
                    prior_merged=prior_merged, exc=exc, step_ids=step_ids)
                error = _api_error(exc, result)
                if call_secrets:
                    error = _redact_error(error, call_secrets)
                raise error from exc
            if raw.get('merged_steps'):
                engine.atomic_write(state_path, json.dumps(loaded, ensure_ascii=False, indent=2))
    except LiteOrcheError as exc:
        if call_secrets:
            _redact_error(exc, call_secrets)
        raise
    except wt.WorktreeError as exc:
        result = None
        if loaded is not None:
            result = _merge_failure_result(
                loaded, approve, str(exc), selected=selected,
                prior_merged=prior_merged, exc=exc, step_ids=step_ids)
        error = _api_error(exc, result)
        if call_secrets:
            error = _redact_error(error, call_secrets)
        raise error from exc
    except Exception as exc:
        error = _api_error(exc)
        if call_secrets:
            error = _redact_error(error, call_secrets)
        raise error from exc
    if legacy:
        raw.pop('conflicts', None)
        raw.pop('_fresh_has_conflicts', None)
        if '_combined_has_conflicts' in raw:
            raw['has_conflicts'] = raw.pop('_combined_has_conflicts')
        result = raw
    else:
        result = _merge_result(raw, loaded, prior_merged)
        result['state'] = _path_str(state_path)
        result['state_path'] = _path_str(state_path)
    if call_secrets:
        result = _redact_result(result, call_secrets)
    output = result.get('merge_verify_output')
    if output:
        preview = engine._one_line(output[:200])
        result['error'] += ' Output: ' + preview + ('...' if len(output) > 200 else '')
    if legacy:
        return result
    if isinstance(result, dict) and result.get('ok') is False:
        if result.get('merge_verify_rc') == 124:
            raise ApiTimeoutError(result['error'], result=result)
        raise LiteOrcheError(result.get('error') or 'merge failed', code='failed',
                             exit_code=1, result=result)
    return result


def _clean_result(raw, state, targets, approved, message='', prior_cleaned=None):
    prediction, records = _merge_records(state)
    prior_cleaned = list(prior_cleaned or [])
    state_cleaned = list(state.get('cleaned_steps') or [])
    if isinstance(raw, dict) and raw.get('cleaned'):
        cleaned_steps = list(raw.get('cleaned_steps') or [])
    else:
        cleaned_steps = [sid for sid in state_cleaned if sid not in prior_cleaned]
    items = list(targets) if targets is not None else []
    if targets is None and isinstance(raw, dict):
        items = list(raw.get('targets') or [])
    steps = []
    for item in items:
        sid = item.get('step_id')
        rec = records.get(sid, {})
        changed = list(item.get('changed_files') or rec.get('changed_files') or [])
        if sid in cleaned_steps:
            outcome = 'cleaned'
        elif not approved:
            outcome = 'dry_run'
        elif message:
            outcome = 'refused'
        else:
            outcome = 'not_cleaned'
        step = {
            'step_id': sid,
            'path': item.get('path') or rec.get('path') or '',
            'branch': item.get('branch') or rec.get('branch') or '',
            'changed': changed,
            'changed_files': changed,
            'outcome': outcome,
            'status': outcome,
            'cleaned': sid in cleaned_steps,
        }
        if outcome == 'refused':
            step['reason'] = message
        steps.append(step)
    result = dict(raw) if isinstance(raw, dict) else {}
    result.update({
        'approved': bool(approved),
        'cleaned': bool(raw.get('cleaned')) if isinstance(raw, dict) else bool(cleaned_steps),
        'cleaned_steps': cleaned_steps,
        'already_cleaned_steps': prior_cleaned,
        'all_cleaned_steps': state_cleaned,
        'targets': list(items),
        'worktrees': steps,
        'conflicts': list(prediction.get('conflicts') or []),
        'conflict_files': sorted({name for item in (prediction.get('conflicts') or [])
                                  for name in (item.get('files') or [])}),
        'commits': [],
        'paths': _changed_paths(steps),
        'refusals': [{'reason': message}] if message else [],
        'partial': bool(cleaned_steps) and (raw is None or not result.get('cleaned')),
        'error': message,
    })
    return result


def clean(state, *, approve=False, force=False, step_ids=None, legacy=False, home=None,
          env=None, _require_preview=False):
    from . import parallel_run, worktrees as wt
    from .platform_compat import atomic_write_json
    _require_bool('approve', approve)
    _require_bool('force', force)
    step_ids = _normalize_step_ids(step_ids)
    state_path = None
    loaded = None
    selected = []
    prior_cleaned = []
    call_env = env
    call_secrets = []
    try:
        home, env = _api_opts(home, env)
        call_secrets = _secrets(call_env)
        core_home = rt.ScopedHome(home, env) if env is not None else home
        with parallel_run._parallel_lock(state):
            state_path, loaded = parallel_run._load_parallel_state(state)
            prior_cleaned = list(loaded.get('cleaned_steps') or [])
            if step_ids is not None and not step_ids:
                raw = {'approved': approve, 'cleaned': False, 'targets': []}
            else:
                try:
                    _, selected = wt._selection(loaded, step_ids)
                except wt.WorktreeError as exc:
                    selected = []
                    if approve and _require_preview:
                        raise wt.WorktreeError(f'{exc}. {wt.preview_next("clean")}') from exc
                    raise
                try:
                    raw = wt.clean_worktrees(
                        Path(loaded['repo_root']), loaded, approve=approve, force=force,
                        step_ids=step_ids, save=lambda: atomic_write_json(state_path, loaded),
                        home=core_home, **({'require_preview': True} if approve and _require_preview else {}),
                    )
                except wt.WorktreeError as exc:
                    result = _clean_result(
                        None, loaded, selected, approve, str(exc),
                        prior_cleaned=prior_cleaned)
                    error = _api_error(exc, result)
                    if call_secrets:
                        error = _redact_error(error, call_secrets)
                    raise error from exc
                if raw.get('cleaned'):
                    loaded['last_clean'] = raw
                    engine.atomic_write(state_path, json.dumps(loaded, ensure_ascii=False, indent=2))
    except LiteOrcheError as exc:
        if call_secrets:
            _redact_error(exc, call_secrets)
        raise
    except wt.WorktreeError as exc:
        result = None
        if loaded is not None:
            result = _clean_result(
                None, loaded, selected, approve, str(exc),
                prior_cleaned=prior_cleaned)
        error = _api_error(exc, result)
        if call_secrets:
            error = _redact_error(error, call_secrets)
        raise error from exc
    except Exception as exc:
        error = _api_error(exc)
        if call_secrets:
            error = _redact_error(error, call_secrets)
        raise error from exc
    if legacy:
        return _redact_result(raw, call_secrets) if call_secrets else raw
    result = _clean_result(raw, loaded, selected, approve, '',
                           prior_cleaned=prior_cleaned)
    result['state'] = _path_str(state_path)
    result['state_path'] = _path_str(state_path)
    if call_secrets:
        result = _redact_result(result, call_secrets)
    if isinstance(result, dict) and result.get('ok') is False:
        raise LiteOrcheError(result.get('error') or 'clean failed', code='failed',
                             exit_code=1, result=result)
    return result
