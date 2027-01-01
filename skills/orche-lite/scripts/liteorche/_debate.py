"""Minimal read-only multi-participant debate built on the ask worker path."""

import datetime
import os
from pathlib import Path
import queue
import re
import secrets
import threading
import time

from . import api, orchestration as engine, profiles, runtime as rt, steer
from .api import (ApiTimeoutError, InvalidRequestError, LiteOrcheError,
                  build_ask_prompt)
from .supervisor import cancel_worker, wait_worker

LABELS = ('A', 'B', 'C')


def _normalize_participants(participants):
    if isinstance(participants, str):
        raw = participants.split(',')
    elif isinstance(participants, (list, tuple)):
        raw = list(participants)
    else:
        raise InvalidRequestError('participants must be 2-3 profiles or providers')
    items = []
    for item in raw:
        if not isinstance(item, str):
            raise InvalidRequestError('participant must be a string')
        name = item.strip()
        if not name:
            raise InvalidRequestError('participant must not be empty')
        items.append(name)
    if not 2 <= len(items) <= 3:
        raise InvalidRequestError('debate requires 2 or 3 participants')
    return items


def _hide_identities(text, terms):
    cleaned = sorted({term.strip() for term in terms if len(term.strip()) >= 2},
                     key=len, reverse=True)
    if not cleaned:
        return text
    pattern = re.compile(
        r'(?<![A-Za-z0-9_])('
        + '|'.join(re.escape(term) for term in cleaned)
        + r')(?![A-Za-z0-9_])',
        re.IGNORECASE)
    extension = re.compile(r'\.[A-Za-z][A-Za-z0-9_]*')

    def replace(match):
        # Keep file paths such as providers/pi.py or CLAUDE.md:3 intact.
        if extension.match(text, match.end()):
            return match.group(0)
        return '[REDACTED]'

    return pattern.sub(replace, text)


def build_round1_prompt(question):
    return build_ask_prompt(question).replace(
        "Rules:\n",
        "Rules:\n- Do not reveal your identity, model, provider, company or profile name.\n",
        1)


def build_followup_prompt(round_no, question, own_reply, others, hide=(), *, resumed=False, consensus=False):
    lines = ["You are a read-only investigator. Do NOT edit, create, or delete any files."]
    if not resumed:
        lines.extend([f"Question: {question.strip()}", "", f"Your round {round_no - 1} answer:",
                      _hide_identities(own_reply.strip(), hide), ""])
    lines.append(f"Other participants' round {round_no - 1} answers (anonymous; identities are hidden):")
    for label, reply in others:
        lines.extend([f"[{label}]", _hide_identities(reply.strip(), hide), ""])
    lines.extend([
        f"Round {round_no} task: Review the other answers and supplement or refute them.",
        "Rules:",
        "- Inspect files directly as needed. Never modify the repository.",
        "- Do not reveal or guess your own or any participant's identity, model, "
        "provider, company or profile name.",
        "- Support every factual claim with file:line evidence.",
        "- Keep the answer concise (<= 15 lines).",
    ])
    if consensus:
        lines.append('- End with a line `CONCLUDED: yes` or `CONCLUDED: no`. Say yes only if '
                     'no material disagreement remains.')
    else:
        lines.append('- End with exactly one line: Unverified: <items you could not verify, or none>')
    return "\n".join(lines) + "\n"


def build_steer_prompt(message, hide=(), *, consensus=False, resumed=True):
    continuation = ("Continue in this same session; your earlier answer is kept."
                    if resumed else
                    "The earlier worker finished and cannot be resumed; its work is in the "
                    "current files. Check them and continue from there.")
    lines = [
        "You are a read-only investigator. Do NOT edit, create, or delete any files.",
        continuation,
        "New instruction (it overrides earlier instructions where they differ):",
        _hide_identities(message.strip(), hide),
        "",
        "Rules:",
        "- Inspect files directly as needed. Never modify the repository.",
        "- Do not reveal or guess your own or any participant's identity, model, "
        "provider, company or profile name.",
        "- Support every factual claim with file:line evidence.",
        "- Keep the answer concise (<= 15 lines).",
    ]
    if consensus:
        lines.append('- End with a line `CONCLUDED: yes` or `CONCLUDED: no`. Say yes only if '
                     'no material disagreement remains.')
    else:
        lines.append('- End with exactly one line: Unverified: <items you could not verify, or none>')
    return "\n".join(lines) + "\n"


def _cancel_quietly(worker_id, run_id, home, env, attempt_id=None):
    # The detached supervisor may not have written state.json yet right after
    # launch; keep retrying briefly so an interrupted worker is really stopped.
    # A reused worker still has the previous round's COMPLETED state on disk,
    # so only this attempt's terminal state confirms the stop.
    try:
        store = rt.WorkerStore(None, run_id, worker_id, home=home, env=env)
    except Exception:
        return
    deadline = time.monotonic() + 5.0
    while True:
        try:
            if store.state_path.exists():
                state = store.read_state()
                if attempt_id is None or state.get('attempt_id') == attempt_id:
                    cancel_worker(store)
                    state = store.read_state()
                    if (state.get('status') in rt.TERMINAL_STATES and
                            (attempt_id is None or
                             state.get('attempt_id') == attempt_id)):
                        return
        except Exception:
            pass
        if time.monotonic() >= deadline:
            return
        time.sleep(.05)


def _archive_quietly(worker_id, home, env):
    try:
        engine.archive_quietly(worker_id, **api._opts(home, env))
    except Exception:
        pass


def _can_reuse(worker_id, run_id, home, env):
    try:
        store = engine.lookup(worker_id, run_id, home=home, env=env)
        state = store.read_state()
        return (state.get('status') == rt.COMPLETED and bool(state.get('session_id'))
                and not engine.archived(store))
    except Exception:
        return False


def _wait_states(items, deadline, waiter, run_id, home, env):
    """Wait for all workers in parallel until the shared deadline."""
    outcomes = queue.Queue()
    for item in items:
        store = engine.lookup(item['worker_id'], run_id, home=home, env=env)
        remaining = max(0.0, deadline - time.monotonic())

        def target(item=item, store=store, remaining=remaining):
            try:
                state = waiter(store, remaining)
            except BaseException as exc:
                outcomes.put((item, None, exc))
            else:
                outcomes.put((item, state, None))

        threading.Thread(target=target, daemon=True).start()
    results = {}
    for _ in items:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError()
        try:
            item, state, exc = outcomes.get(timeout=remaining)
        except queue.Empty:
            raise TimeoutError()
        results[item['label']] = (state, exc)
    return results


def debate(question, participants, *, run_id=None, thinking=None, cwd=None, timeout=180,
           rounds=api._DEFAULT_ROUNDS, env=None, home=None, waiter=wait_worker, redact_output=True,
           max_usage=None):
    secret_list = []
    try:
        worker_env = api._api_overlay(home, env)
        secret_list = api._secrets(worker_env) if redact_output else []
        home, env = api._api_opts(home, env)
        participants = _normalize_participants(participants)
        if not isinstance(question, str):
            raise InvalidRequestError('question must be a string')
        if not question.strip():
            raise InvalidRequestError('empty question')
        api._require_number('timeout', timeout)
        if cwd is not None:
            cwd = os.fspath(cwd)
        if run_id is None:
            run_id = f"r{datetime.datetime.now():%Y%m%d%H%M%S}-{secrets.token_hex(2)}"
        try:
            cwd_path = str(Path(cwd or '.').resolve(strict=True))
        except OSError as exc:
            raise InvalidRequestError('invalid cwd: ' + str(exc)) from exc
        profile_home = engine.profile_home_for(home, env)
        if rounds is api._DEFAULT_ROUNDS:
            rounds = profiles.load_setting('debate_rounds', profile_home)
        else:
            rounds = profiles.validate_setting('debate_rounds', rounds)
        identity_terms = set()
        for participant in participants:
            profile = profiles.resolve_profile(participant, home=profile_home,
                                               project_dir=cwd_path)
            rt.validate_read_only_profile(profile['provider'], profile, home=profile_home)
            for term in (participant, profile.get('name'), profile.get('provider'),
                         profile.get('model')):
                if isinstance(term, str) and term.strip():
                    identity_terms.add(term.strip())

        guard = engine.launch_guard(home=home, env=env, max_usage=max_usage)
        for participant in participants:
            guard(participant, cwd_path)
        opts = api._opts(home, env)
        dispatch_opts = {}
        if home is not None:
            dispatch_opts['home'] = home
        if worker_env is not None:
            dispatch_opts['env'] = worker_env
        if env is not None:
            dispatch_opts['runtime_env'] = env
        result = {'run_id': run_id,
                  'labels': dict(zip(LABELS, participants)),
                  'rounds': []}
        spec_base = dict(cmd='ask', provider=None, thinking=thinking, cwd=cwd_path,
                         read_only=True, phase='debate',
                         step_title=api._question_title(question, worker_env))
        deadline = time.monotonic() + timeout
        consensus = rounds == 'until-agreed'
        launched = []
        attempts = {}

        def dispatch(participant, prompt, reuse=None):
            spec = dict(spec_base, provider=participant)
            row = {}
            try:
                worker = engine.dispatch(run_id, spec, prompt, row, lambda: None,
                                         reuse=reuse, **dispatch_opts)
            except BaseException:
                worker_id = row.get('worker_id')
                if worker_id:
                    attempts[worker_id] = row.get('attempt_id')
                    if worker_id not in launched:
                        launched.append(worker_id)
                raise
            attempts[worker] = row.get('attempt_id')
            if worker not in launched:
                launched.append(worker)
            return worker

        def run_round(round_no, entries):
            def check_deadline():
                if deadline - time.monotonic() <= 0:
                    raise TimeoutError()

            def launch(pending):
                if round_no > 1 or launched:
                    for entry in pending:
                        guard(entry['participant'], cwd_path)
                items = []
                for entry in pending:
                    check_deadline()
                    worker = None
                    reused = False
                    if entry.get('reuse') and _can_reuse(entry['reuse'], run_id, home, env):
                        try:
                            worker = dispatch(entry['participant'], entry['resume_prompt'],
                                              reuse=entry['reuse'])
                            reused = True
                        except Exception:
                            worker = None
                    if worker is None:
                        worker = dispatch(entry['participant'], entry['prompt'])
                    items.append({'label': entry['label'],
                                  'participant': entry['participant'],
                                  'prompt': entry['prompt'], 'worker_id': worker,
                                  'reused_session': reused})
                return items

            def followup(item, state):
                while isinstance(state, dict) and state.get('status') == rt.COMPLETED:
                    store = engine.lookup(item['worker_id'], run_id, home=home, env=env)
                    wstate = store.read_state()
                    attempt = wstate.get('attempt_id')
                    record = steer.claim_followup(store, attempt) if attempt else None
                    if not record:
                        break
                    resumed = steer.can_resume(wstate, store.root)
                    prompt = build_steer_prompt(record['message'], identity_terms,
                                                consensus=consensus, resumed=resumed)
                    old_worker = item['worker_id']
                    try:
                        guard(item['participant'], cwd_path)
                        worker = dispatch(item['participant'], prompt,
                                          reuse=old_worker if resumed else None)
                    except Exception as exc:
                        steer.refuse_followup(
                            store, record, 'The worker could not continue: ' + str(exc))
                        break
                    item['worker_id'] = worker
                    if not resumed and worker != old_worker:
                        _archive_quietly(old_worker, home, env)
                        launched.append(worker)
                    new_state = rt.WorkerStore(None, run_id, worker, home=home, env=env).read_state()
                    attempts[worker] = new_state.get('attempt_id')
                    steer.deliver_followup(store, record, new_state.get('attempt_id'))
                    outcomes = _wait_states([item], deadline, waiter, run_id, home, env)
                    state, exc = outcomes[item['label']]
                    if isinstance(exc, TimeoutError):
                        raise TimeoutError()
                    if exc is not None:
                        return None, exc
                return state, None

            def collect(items):
                outcomes = _wait_states(items, deadline, waiter, run_id, home, env)
                answers, failures, retries = [], [], []
                for item in items:
                    state, exc = outcomes[item['label']]
                    if isinstance(exc, TimeoutError):
                        raise TimeoutError()
                    if exc is None:
                        state, exc = followup(item, state)
                        if isinstance(exc, TimeoutError):
                            raise TimeoutError()
                    if exc is not None:
                        _cancel_quietly(item['worker_id'], run_id, home, env,
                                        attempts.get(item['worker_id']))
                        failures.append({'label': item['label'], 'status': 'ERROR',
                                         'error': str(exc) or type(exc).__name__})
                        continue
                    status = state.get('status') if isinstance(state, dict) else None
                    if status == rt.COMPLETED:
                        reply = engine.extract_reply(item['worker_id'], **opts)
                        if reply.strip():
                            answers.append({'label': item['label'], 'reply': reply,
                                            'worker_id': item['worker_id'],
                                            'reused_session': item['reused_session']})
                        elif item['reused_session']:
                            retries.append(item)
                        else:
                            failures.append({'label': item['label'], 'status': 'empty_reply'})
                    else:
                        if status not in (rt.FAILED, rt.CANCELLED, rt.CRASHED):
                            _cancel_quietly(item['worker_id'], run_id, home, env,
                                            attempts.get(item['worker_id']))
                        if item['reused_session'] and status in (rt.FAILED, rt.CRASHED):
                            retries.append(item)
                        else:
                            failures.append({'label': item['label'],
                                             'status': status or 'FAILED'})
                return answers, failures, retries

            answers, failures, retries = collect(launch(entries))
            if retries:
                retry_entries = [
                    {'label': item['label'], 'participant': item['participant'],
                     'prompt': item['prompt']}
                    for item in retries
                ]
                retry_answers, retry_failures, _ = collect(launch(retry_entries))
                answers.extend(retry_answers)
                failures.extend(retry_failures)
            order = {entry['label']: index for index, entry in enumerate(entries)}
            answers.sort(key=lambda answer: order[answer['label']])
            failures.sort(key=lambda failure: order[failure['label']])
            round_entry = {'round': round_no, 'answers': answers}
            if failures:
                round_entry['failed'] = failures
            result['rounds'].append(round_entry)
            if len(answers) < 2:
                raise LiteOrcheError(
                    f'debate: quorum not met in round {round_no}',
                    code='quorum_failed', exit_code=1, result=result)
            return answers

        with engine.file_lock('steer-owner-' + run_id):
            try:
                answers = run_round(1, [
                    {'label': label, 'participant': participant,
                     'prompt': build_round1_prompt(question)}
                    for label, participant in zip(LABELS, participants)
                ])
                def redact(text):
                    return api._redact(text, secret_list) if secret_list else text
                round_no = 1
                while consensus or round_no < rounds:
                    round_no += 1
                    entries = []
                    for answer in answers:
                        label = answer['label']
                        others = [(other['label'], redact(other['reply']))
                                  for other in answers if other['label'] != label]
                        entries.append({
                            'label': label,
                            'participant': result['labels'][label],
                            'prompt': build_followup_prompt(round_no, question, redact(answer['reply']),
                                                            others, hide=identity_terms, consensus=consensus),
                            'resume_prompt': build_followup_prompt(round_no, question, '', others,
                                                                   hide=identity_terms, resumed=True,
                                                                   consensus=consensus),
                            'reuse': answer['worker_id'],
                        })
                    answers = run_round(round_no, entries)
                    if consensus and len(answers) == len(entries) and all(
                            answer['reply'].rstrip('\r\n').splitlines()[-1:] == ['CONCLUDED: yes']
                            for answer in answers):
                        break
                for worker in launched:
                    _archive_quietly(worker, home, env)
                return api._redact_result(result, secret_list)
            except TimeoutError:
                for worker in launched:
                    _cancel_quietly(worker, run_id, home, env, attempts.get(worker))
                for worker in launched:
                    _archive_quietly(worker, home, env)
                error = ApiTimeoutError('debate: timed out', result=result)
                raise api._redact_error(error, secret_list)
            except BaseException as exc:
                for worker in launched:
                    _cancel_quietly(worker, run_id, home, env, attempts.get(worker))
                for worker in launched:
                    _archive_quietly(worker, home, env)
                if isinstance(exc, (KeyboardInterrupt, SystemExit)):
                    raise
                if isinstance(exc, LiteOrcheError):
                    if exc.result is None:
                        exc.result = result
                    raise api._redact_error(exc, secret_list)
                raise api._redact_error(api._api_error(exc), secret_list) from exc
    except LiteOrcheError as exc:
        raise api._redact_error(exc, secret_list)
    except Exception as exc:
        raise api._redact_error(api._api_error(exc), secret_list) from exc
