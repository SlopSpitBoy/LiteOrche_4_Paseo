"""Per-worker detached supervisor for liteorche.

Runs one independent supervisor process per worker attempt. The supervisor
holds the worker lock, drives the provider CLI over stdin/stdout/stderr,
records normalized events, handles the live permission mailbox and persists
the final worker state plus an optional usage ledger record.

Standard library only, Python 3.9+.
"""

import importlib
import json
import os
from pathlib import Path
import queue
import re
import subprocess
import sys
import threading
import time
from datetime import datetime, timezone

try:
    from .platform_compat import (acquire_lock, clean_env, detached_popen, detached_popen_kwargs,
                                  redact_literal as _redact, resolve_safe_executable, merge_env,
                                  secret_values as _secret_values, terminate_process_tree)
    from .runtime import (ADAPTERS, make_adapter, CANCELLED, COMPLETED, CRASHED, FAILED, RETRY_WITH_APPROVAL,
                          RUNNING, STARTING, TERMINAL_STATES, WAITING_PERMISSION,
                          WAITING_INPUT, WorkerStore)
    from .providers.codex import command_succeeded as codex_command_succeeded, sandbox_service_unavailable
    from .profiles import resolve_profile
    from .usage import record_usage
    from . import steer
except ImportError:  # pragma: no cover - direct script execution
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
    from liteorche.platform_compat import (acquire_lock, clean_env, detached_popen, detached_popen_kwargs,
                                           redact_literal as _redact, resolve_safe_executable, merge_env,
                                           secret_values as _secret_values, terminate_process_tree)
    from liteorche.runtime import (ADAPTERS, make_adapter, CANCELLED, COMPLETED, CRASHED, FAILED, RETRY_WITH_APPROVAL,
                                   RUNNING, STARTING, TERMINAL_STATES, WAITING_PERMISSION,
                                   WAITING_INPUT, WorkerStore)
    from liteorche.providers.codex import command_succeeded as codex_command_succeeded, sandbox_service_unavailable
    from liteorche.profiles import resolve_profile
    from liteorche.usage import record_usage
    from liteorche import steer


def process_start_time(pid):
    """Return a stable OS process identity token, or None when unavailable."""
    if type(pid) is not int or pid <= 0:
        return None
    try:
        if sys.platform.startswith('linux'):
            stat = Path('/proc/%d/stat' % pid).read_bytes()
            ticks = int(stat.rsplit(b')', 1)[1].split()[19])
            boot = Path('/proc/sys/kernel/random/boot_id').read_text().strip()
            return '%s:%d' % (boot, ticks) if boot else None
        if os.name == 'nt':
            import ctypes
            from ctypes import wintypes
            kernel = ctypes.WinDLL('kernel32')
            kernel.OpenProcess.restype = wintypes.HANDLE
            handle = kernel.OpenProcess(0x1000, False, pid)
            if not handle:
                return None
            handle = wintypes.HANDLE(handle)
            try:
                times = [wintypes.FILETIME() for _ in range(4)]
                if kernel.GetProcessTimes(handle, *(ctypes.byref(t) for t in times)):
                    return (times[0].dwHighDateTime << 32) | times[0].dwLowDateTime
            finally:
                kernel.CloseHandle(handle)
            return None
        try:
            result = subprocess.run(['/bin/ps', '-p', str(pid), '-o', 'lstart='],
                                    capture_output=True, text=True, check=True, timeout=2,
                                    env={'LC_ALL': 'C', 'TZ': 'UTC'})
            stamp = result.stdout.strip()
            datetime.strptime(stamp, '%a %b %d %H:%M:%S %Y')
            return stamp
        except (OSError, ValueError, subprocess.SubprocessError):
            if sys.platform != 'darwin':
                raise
            return _libproc_start_time(pid)
    except (OSError, ValueError, IndexError, OverflowError, subprocess.SubprocessError):
        return None


def _libproc_start_time(pid):
    """macOS fallback in the ``ps lstart`` form, for when ``ps`` cannot run."""
    try:
        import ctypes
        info = ctypes.create_string_buffer(136)  # struct proc_bsdinfo
        libproc = ctypes.CDLL('/usr/lib/libproc.dylib')
        if libproc.proc_pidinfo(pid, 3, ctypes.c_uint64(0), info, len(info)) != len(info):
            return None
        seconds = ctypes.c_uint64.from_buffer(info, 120).value  # pbi_start_tvsec
        started = datetime.fromtimestamp(seconds, timezone.utc)
        # ps pads the day with a space, and saved tokens are compared as text.
        return '%s %2d %s' % (started.strftime('%a %b'), started.day,
                              started.strftime('%H:%M:%S %Y'))
    except (ImportError, OSError, AttributeError, ValueError, OverflowError):
        return None


def _terminate_saved_child(state, allow_live_pgid_fallback=False):
    pid = state.get('pid')
    start = state.get('pid_start_time')
    if type(pid) is not int or pid <= 1 or pid == os.getpid():
        return
    if not start:
        if not allow_live_pgid_fallback or not hasattr(os, 'getpgid'):
            return
    try:
        if hasattr(os, 'getpgid') and os.getpgid(pid) != pid:
            return
        if start:
            if process_start_time(pid) != start:
                return
        elif not allow_live_pgid_fallback:
            return
        terminate_process_tree(pid)
    except (OSError, ValueError, OverflowError, subprocess.SubprocessError):
        pass


_PROTOCOL_KEEP_KEYS = {
    'SESSION_STARTED': frozenset(('session_id',)),
    'PERMISSION_REQUEST': frozenset(('request_id', 'raw_request_id', 'req_id')),
}


def _now():
    return datetime.now(timezone.utc).isoformat()


def _event_to_dict(event):
    if isinstance(event, dict):
        data = event.get('data')
        return {
            'type': event.get('type', 'MESSAGE'),
            'data': data if isinstance(data, dict) else {},
            'ts': event.get('ts') or _now(),
        }
    data = getattr(event, 'data', None)
    return {
        'type': getattr(event, 'type', 'MESSAGE'),
        'data': data if isinstance(data, dict) else {},
        'ts': getattr(event, 'ts', None) or _now(),
    }


def _request_id(data):
    for key in ('raw_request_id', 'request_id', 'req_id', 'id'):
        value = data.get(key)
        if value is not None:
            return value
    return None


def run_supervisor(store, adapter, cmd, prompt, cwd, attempt_id, usage_root=None,
                   provider_name='', model='', poll_interval=0.1, permission_timeout=300,
                   live_permission=False, read_only=False, profile_env=None):
    """Run one worker attempt under the worker lock and return the final state."""
    overrides = {key: str(value) for key, value in (profile_env or {}).items()}
    secrets = _secret_values(overrides)
    error_secrets = _secret_values(merge_env(os.environ, overrides))
    lock = acquire_lock(store.lock_path)
    proc = None
    stdout_thread = None
    stderr_thread = None
    try:
        started_at = _now()
        started_mono = time.monotonic()
        state = {
            'status': STARTING,
            'supervisor_pid': os.getpid(),
            'supervisor_start_time': process_start_time(os.getpid()),
            'pid': None,
            'pid_start_time': None,
            'attempt_id': attempt_id,
            'started_at': started_at,
            'updated_at': started_at,
            'cwd': str(cwd) if cwd is not None else None,
            'provider': provider_name or getattr(adapter, 'name', ''),
            'session_id': None,
            'last_message': None,
            'usage': None,
        }
        initial = store.update_state(lambda _: state)
        if initial['status'] != STARTING:
            return initial

        def persist():
            return store.update_state(lambda current: state if
                                      current.get('attempt_id') == attempt_id else None)

        capabilities = adapter.capabilities
        live_mode = bool(not read_only and live_permission and capabilities.supports_live_permission)
        prompt_via_stdin = getattr(adapter, 'prompt_via_stdin', True)
        popen_kwargs = detached_popen_kwargs(no_window=True)
        popen_kwargs.setdefault('close_fds', True)
        popen_kwargs['env'] = clean_env(overrides=overrides)
        try:
            proc = subprocess.Popen(
                cmd,
                cwd=str(cwd) if cwd is not None else None,
                stdin=subprocess.PIPE if (prompt_via_stdin or live_mode) else subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                encoding='utf-8',
                errors='replace',
                **popen_kwargs
            )
        except Exception:
            state['status'] = FAILED
            state['updated_at'] = _now()
            persist()
            raise

        state['status'] = RUNNING
        state['pid'] = proc.pid
        state['pid_start_time'] = process_start_time(proc.pid)
        state['updated_at'] = _now()
        running = persist()
        if running['status'] != RUNNING:
            return running

        completion = {}
        completed = threading.Event()
        approval_scope = getattr(capabilities, 'approval_scope', 'none')

        shared = {'session_id': None, 'last_message': None, 'usage': None, 'stderr': [],
                  'non_json': [], 'last_error': None}
        is_codex = state['provider'] == 'codex'
        sandbox_unavailable = threading.Event()
        command_succeeded = threading.Event()
        shared_lock = threading.Lock()
        event_lock = threading.Lock()
        perm_queue = queue.Queue()
        retry_with_approval = False
        req_seq = 0

        def append_event(event):
            with event_lock:
                keep = _PROTOCOL_KEEP_KEYS.get(event.get('type'), ())
                if getattr(adapter, 'redact_session_id', False):
                    keep = ()
                data = _redact(event['data'], secrets, keep)
                store.append_event(dict(event, data=data))
                return data

        def sync_shared():
            with shared_lock:
                state['session_id'] = shared['session_id']
                state['last_message'] = shared['last_message']
                state['usage'] = shared['usage']

        def send_stdin(text):
            if text is None or proc.stdin is None:
                return
            try:
                payload = text if text.endswith('\n') else text + '\n'
                proc.stdin.write(payload)
                proc.stdin.flush()
            except (OSError, ValueError):
                pass

        def read_stdout():
            try:
                for raw in proc.stdout:
                    line = raw.rstrip('\r\n')
                    if not line and not getattr(adapter, 'keep_blank_lines', False):
                        continue
                    try:
                        events = adapter.parse_line(line) or []
                    except Exception as exc:
                        append_event({
                            'type': 'ERROR',
                            'data': {'reason': 'parse_line_failed', 'message': str(exc),
                                     'line': _redact(line, secrets)[:500]},
                            'ts': _now(),
                        })
                        continue
                    text_line = line.strip()
                    if not events and text_line and not text_line.startswith('{'):
                        with shared_lock:
                            if len(shared['non_json']) < 20:
                                # Redact first: cutting could split a secret.
                                shared['non_json'].append(_redact(text_line, error_secrets)[:300])
                    for event in events:
                        event_dict = _event_to_dict(event)
                        raw_data = event_dict['data']
                        data = append_event(event_dict) or {}
                        etype = event_dict.get('type')
                        if is_codex and etype == 'TOOL_CALL' and codex_command_succeeded(raw_data):
                            command_succeeded.set()
                        if etype == 'ERROR' and data.get('message'):
                            if is_codex and (raw_data.get('reason') == 'codex_sandbox_unavailable'
                                             or sandbox_service_unavailable(raw_data.get('message'))):
                                sandbox_unavailable.set()
                            with shared_lock:
                                shared['last_error'] = str(data['message'])
                        if etype == 'SESSION_STARTED':
                            sid = raw_data.get('session_id')
                            if sid is None:
                                sid = raw_data.get('id')
                            # A redacted ID is unusable, so save none rather than a secret.
                            if (getattr(adapter, 'redact_session_id', False)
                                    and data.get('session_id') != sid):
                                sid = None
                            if sid is not None:
                                with shared_lock:
                                    shared['session_id'] = sid
                        elif etype == 'MESSAGE':
                            text = data.get('text')
                            if text is None:
                                text = data.get('content')
                            if text is None:
                                text = data.get('message')
                            if text is not None and not (
                                    completed.is_set()
                                    and getattr(adapter, 'completion_is_final', False)):
                                with shared_lock:
                                    shared['last_message'] = text
                        elif etype == 'USAGE':
                            with shared_lock:
                                shared['usage'] = dict(data)
                        elif etype == COMPLETED:
                            completion.update(data)
                            if getattr(adapter, 'result_overrides_message', False):
                                result_text = data.get('result')
                                if isinstance(result_text, str) and result_text:
                                    with shared_lock:
                                        shared['last_message'] = result_text
                            completed.set()
                        elif etype == 'PERMISSION_REQUEST':
                            perm_queue.put((dict(event_dict, data=data), raw_data))
            finally:
                try:
                    proc.stdout.close()
                except Exception:
                    pass

        def read_stderr():
            try:
                for raw in proc.stderr:
                    if is_codex and sandbox_service_unavailable(raw):
                        sandbox_unavailable.set()
                    with shared_lock:
                        shared['stderr'].append(raw.rstrip('\r\n'))
                        if len(shared['stderr']) > 50:
                            del shared['stderr'][0]
            finally:
                try:
                    proc.stderr.close()
                except Exception:
                    pass

        def close_stdin():
            if proc.stdin is None:
                return
            try:
                proc.stdin.close()
            except (OSError, ValueError):
                pass

        stdout_thread = threading.Thread(target=read_stdout, name='liteorche-stdout', daemon=True)
        stderr_thread = threading.Thread(target=read_stderr, name='liteorche-stderr', daemon=True)
        stdout_thread.start()
        stderr_thread.start()

        if prompt is not None and prompt_via_stdin:
            formatter = getattr(adapter, 'format_user_message', None) if live_mode else None
            send_stdin(formatter(str(prompt)) if formatter else str(prompt))
        if not live_mode:
            close_stdin()

        def deny_unsupported(req_id, raw):
            nonlocal retry_with_approval
            append_event({
                'type': 'PERMISSION_DENIED',
                'data': {
                    'req_id': req_id,
                    'request': raw,
                    'decision': 'deny',
                    'reason': 'live_permission_unsupported',
                    'approval_scope': approval_scope,
                },
                'ts': _now(),
            })
            retry_with_approval = True
            if proc.poll() is None:
                try:
                    terminate_process_tree(proc.pid)
                except (ProcessLookupError, PermissionError, OSError, ValueError):
                    pass

        def handle_permission(event_dict, raw_data):
            nonlocal retry_with_approval, approval_scope, req_seq
            data = event_dict.get('data') or {}
            raw = raw_data or {}
            raw_req_id = _request_id(raw)
            if raw_req_id is None:
                req_seq += 1
                raw_req_id = 'req-%d' % req_seq
            req_id = str(raw_req_id)
            if not live_mode:
                deny_unsupported(req_id, raw)
                return
            try:
                store.write_permission_request(req_id, dict(data, raw_request_id=raw_req_id))
            except FileExistsError:
                append_event({
                    'type': 'ERROR',
                    'data': {'reason': 'duplicate_permission_request', 'req_id': req_id},
                    'ts': _now(),
                })
                return
            sync_shared()
            state['status'] = WAITING_PERMISSION
            state['permission_request_id'] = req_id
            state['updated_at'] = _now()
            if persist()['status'] != WAITING_PERMISSION:
                return

            deadline = time.monotonic() + max(0.0, float(permission_timeout))
            response = None
            expiry_tries = 0
            while True:
                if completed.is_set() or store.read_state().get('status') in TERMINAL_STATES:
                    return
                try:
                    response = store.consume_permission_response(req_id)
                except Exception:
                    response = None
                if response is not None:
                    break
                if proc.poll() is not None:
                    break
                if time.monotonic() >= deadline:
                    # False: an answer beat the expiry; the next pass consumes it.
                    try:
                        if store.expire_permission(req_id):
                            break
                    except (OSError, ValueError):
                        pass
                    expiry_tries += 1
                    if expiry_tries >= 5:
                        # Unwritable storage: an answer published after this check is lost.
                        try:
                            response = store.published_response(req_id)
                        except (OSError, ValueError):
                            pass
                        break
                time.sleep(max(0.01, poll_interval))

            if response is not None:
                decision = 'allow' if response.get('decision') == 'allow' else 'deny'
                updated_input = response.get('updated_input') if decision == 'allow' else None
                if decision == 'allow' and updated_input is None:
                    updated_input = raw.get('tool_input')
                try:
                    formatted = adapter.format_permission_response(
                        raw_req_id, decision, updated_input)
                except Exception as exc:
                    formatted = None
                    append_event({
                        'type': 'ERROR',
                        'data': {'reason': 'format_permission_response_failed',
                                 'message': str(exc), 'req_id': req_id},
                        'ts': _now(),
                    })
                send_stdin(formatted)
                sync_shared()
                state['status'] = RUNNING
                state['updated_at'] = _now()
                persist()
            elif proc.poll() is not None:
                return
            else:
                try:
                    formatted = adapter.format_permission_response(raw_req_id, 'deny', None)
                except Exception:
                    formatted = None
                send_stdin(formatted)
                append_event({
                    'type': 'PERMISSION_DENIED',
                    'data': {
                        'req_id': req_id,
                        'request': raw,
                        'decision': 'deny',
                        'reason': 'permission_timeout',
                        'approval_scope': approval_scope,
                    },
                    'ts': _now(),
                })
                retry_with_approval = True
                sync_shared()
                state['status'] = RUNNING
                state['updated_at'] = _now()
                persist()

        interrupted = None

        def take_steer():
            """Stop the CLI for a claimed instruction, unless it is finishing anyway."""
            nonlocal interrupted
            if (interrupted or completed.is_set() or retry_with_approval
                    or not perm_queue.empty() or not state['session_id']):
                return
            record = steer.read(store, attempt_id)
            if not record or record.get('status') != 'claimed' or proc.poll() is not None:
                return
            if not steer.move(store, attempt_id, record['request_id'], ('claimed',),
                              status='interrupting'):
                return
            try:
                terminate_process_tree(proc.pid)
            except (OSError, ValueError, subprocess.SubprocessError):
                pass  # the outcome below decides, not the signal call
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                steer.move(store, attempt_id, record['request_id'], ('interrupting',),
                           status='rejected', reason='The worker could not be stopped; it '
                           'keeps running. Steer again, or let it finish.')
                return
            interrupted = record['request_id']

        last_shared = (state['session_id'], state['last_message'], state['usage'])
        while proc.poll() is None:
            while True:
                try:
                    event_dict = perm_queue.get_nowait()
                except queue.Empty:
                    break
                handle_permission(*event_dict)
            if live_mode and completed.is_set() and not proc.stdin.closed:
                close_stdin()
            sync_shared()
            current = (state['session_id'], state['last_message'], state['usage'])
            if current != last_shared:
                state['updated_at'] = _now()
                persist()
                last_shared = current
            take_steer()
            time.sleep(max(0.01, poll_interval))

        for thread in (stdout_thread, stderr_thread):
            if thread is not None:
                thread.join(timeout=5.0)

        while True:
            try:
                event_dict = perm_queue.get_nowait()
            except queue.Empty:
                break
            if not live_mode:
                handle_permission(*event_dict)

        ended_at = _now()
        if getattr(adapter, 'keep_blank_lines', False):
            text = adapter.final_text()
            if text:
                data = append_event(_event_to_dict({'type': 'MESSAGE', 'data': {'text': text}}))
                with shared_lock:
                    shared['last_message'] = data.get('text')
        if getattr(adapter, 'requires_completion_event', False) and not completed.is_set() and not interrupted:
            append_event({
                'type': 'ERROR',
                'data': {
                    'reason': 'missing_result',
                    'message': 'provider ended without a valid final result event',
                },
                'ts': _now(),
            })
            completion['is_error'] = True
        sync_shared()
        # Decided before the exit code: a CLI may exit 0 when told to stop.
        # So is an error result printed while stopping: the interrupt is decisive.
        # A successful result means the work finished before the stop took effect.
        finished = completed.is_set() and not completion.get('is_error')
        sandbox_failure = sandbox_unavailable.is_set() and not command_succeeded.is_set()
        if sandbox_failure:
            final_status = FAILED
        elif interrupted and not finished:
            final_status = CANCELLED
            state['steer_request_id'] = interrupted
        elif not read_only and (retry_with_approval or completion.get('permission_denials')):
            final_status = RETRY_WITH_APPROVAL
        elif completion.get('is_error'):
            final_status = FAILED
        elif proc.returncode == 0 or interrupted:
            final_status = COMPLETED
        elif proc.returncode is not None and proc.returncode < 0:
            final_status = CRASHED
        else:
            final_status = FAILED

        state.update({
            'status': final_status,
            'updated_at': ended_at,
            'ended_at': ended_at,
            'returncode': proc.returncode,
        })
        if final_status == RETRY_WITH_APPROVAL:
            state['approval_scope'] = approval_scope
        if final_status in (FAILED, CRASHED):
            with shared_lock:
                lines = ([line for line in shared['stderr'] if line.strip()]
                         or list(shared['non_json']))
                last_error = shared['last_error']
            # Redact the whole text before cutting it, so no secret is split.
            output = _redact('\n'.join(lines), error_secrets)
            tail = '\n'.join(output.splitlines()[-15:])[-1200:]
            if tail:
                append_event({'type': 'ERROR', 'data': {'reason': 'stderr', 'message': tail},
                              'ts': _now()})
                state['stderr_tail'] = tail
            summary = next((line for line in reversed(output.splitlines()) if line.strip()),
                           None) or _redact(last_error or '', error_secrets)
            if sandbox_failure:
                summary = ('Codex Windows sandbox service is unavailable, so file reads failed. '
                           'Read-only permissions were not loosened. Repair or update Codex, or '
                           'assign claude/pi to read-only roles (agy is best-effort).')
            state['error'] = ' '.join(summary.split())[:300]
        final = persist()

        if state.get('usage') is not None:
            usage_data = state['usage']
            provider = provider_name
            if not provider:
                try:
                    provider = adapter.name
                except Exception:
                    provider = ''
            entry = {
                'run_id': store.run_id,
                'worker_id': store.worker_id,
                'attempt_id': attempt_id,
                'provider': provider,
                'model': model,
                'started_at': started_at,
                'ended_at': ended_at,
                'duration_sec': max(0.0, time.monotonic() - started_mono),
                'retries': usage_data.get('retries'),
                'input_tokens': usage_data.get('input_tokens'),
                'output_tokens': usage_data.get('output_tokens'),
                'cached_tokens': usage_data.get('cached_tokens'),
                'cache_creation_tokens': usage_data.get('cache_creation_tokens'),
                'reasoning_tokens': usage_data.get('reasoning_tokens'),
                'cost_usd': usage_data.get('cost_usd'),
                'cost_estimated': bool(usage_data.get('cost_estimated', False)),
                'raw_cumulative': bool(usage_data.get('raw_cumulative', False)),
            }
            if getattr(adapter, 'records_total_tokens', False):
                entry['total_tokens'] = usage_data.get('total_tokens')
            try:
                record_usage(usage_root, entry)
            except Exception as exc:
                append_event({
                    'type': 'ERROR',
                    'data': {'reason': 'record_usage_failed', 'message': str(exc)},
                    'ts': _now(),
                })

        return final
    finally:
        if proc is not None:
            for stream in (proc.stdin, proc.stdout, proc.stderr):
                try:
                    if stream is not None:
                        stream.close()
                except Exception:
                    pass
            if proc.poll() is None:
                try:
                    terminate_process_tree(proc.pid)
                except Exception:
                    pass
                try:
                    proc.wait(timeout=5)
                except Exception:
                    pass
        try:
            lock.close()
        except Exception:
            pass


def launch_detached_supervisor(python_exe, supervisor_script_or_module, config_path,
                               store, ready_timeout=10.0, env=None):
    """Launch a detached supervisor process and wait until it becomes ready."""
    try:
        with open(config_path, encoding='utf-8') as stream:
            attempt_id = json.load(stream)['attempt_id']
        target = str(supervisor_script_or_module)
        if Path(target).is_absolute():
            args = [python_exe, target, str(config_path)]
        else:
            args = [python_exe, '-m', target, str(config_path)]
    except Exception as exc:
        exc.not_started = True
        raise
    try:
        proc = detached_popen(args, no_window=True, stdin=subprocess.DEVNULL,
                              stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                              env=clean_env(overrides=env))
    except Exception as exc:  # Popen rejects these before spawning.
        exc.not_started = True
        raise
    deadline = time.monotonic() + ready_timeout
    while True:
        state = store.read_state()
        status = state.get('status') if state.get('attempt_id') == attempt_id else None
        if status == RUNNING or status in TERMINAL_STATES or status in (
                WAITING_PERMISSION, WAITING_INPUT):
            return proc
        if proc.poll() is not None:
            return proc
        if status is not None and store.check_liveness() == CRASHED:
            return proc
        if time.monotonic() >= deadline:
            raise TimeoutError('Supervisor did not become ready in time')
        time.sleep(0.05)


def wait_worker(store, timeout=300, poll_interval=0.1):
    """Wait until a worker reaches a terminal or actionable state."""
    deadline = time.monotonic() + timeout
    while True:
        state = store.read_state()
        status = state.get('status')
        if status is not None and store.check_liveness() == CRASHED:
            def mark_crashed(current):
                if store.check_liveness() == CRASHED:
                    _terminate_saved_child(current)
                    return dict(current, status=CRASHED, updated_at=_now())
            state = store.update_state(mark_crashed)
            status = state.get('status')
        if status in TERMINAL_STATES or status in (WAITING_PERMISSION, WAITING_INPUT):
            return state
        if time.monotonic() >= deadline:
            raise TimeoutError('Timed out waiting for worker')
        time.sleep(max(0.01, poll_interval))


def cancel_worker(store):
    """Terminate the worker process tree and mark the worker as cancelled."""
    child = None

    def cancel(current):
        nonlocal child
        if current.get('status') == WAITING_INPUT:
            # The previous process may have exited and its PID may be reused.
            return dict(current, status=CANCELLED, updated_at=_now())
        if current.get('status') not in (STARTING, RUNNING, WAITING_PERMISSION, CRASHED):
            return None
        if store.check_liveness() == CRASHED:
            _terminate_saved_child(current)
            return None
        child = current
        return dict(current, status=CANCELLED, updated_at=_now())

    updated = store.update_state(cancel)
    if child is not None:
        _terminate_saved_child(child, allow_live_pgid_fallback=True)
    return updated


def _load_adapter(spec):
    if isinstance(spec, dict):
        module = spec.get('module') or spec.get('adapter_module')
        attr = (spec.get('attr') or spec.get('adapter_attr') or spec.get('class')
                or spec.get('factory'))
    else:
        text = str(spec)
        if ':' in text:
            module, attr = text.split(':', 1)
        elif '.' in text:
            module, attr = text.rsplit('.', 1)
        else:
            module, attr = text, None
    obj = importlib.import_module(module)
    if attr:
        for part in attr.split('.'):
            obj = getattr(obj, part)
    if isinstance(obj, type):
        return obj()
    if not hasattr(obj, 'capabilities') or not hasattr(obj, 'parse_line'):
        obj = obj()
    return obj


def main(argv=None):
    """CLI entry point: python -m liteorche.supervisor CONFIG.json."""
    argv = list(sys.argv[1:] if argv is None else argv)
    if len(argv) != 1:
        sys.stderr.write('usage: supervisor.py CONFIG.json\n')
        return 2
    with open(argv[0], encoding='utf-8') as stream:
        config = json.load(stream)
    store_cfg = config.get('store')
    if isinstance(store_cfg, dict):
        store = WorkerStore(store_cfg.get('root'), store_cfg.get('run_id'),
                            store_cfg.get('worker_id'))
    elif isinstance(store_cfg, str):
        store = WorkerStore(store_cfg, config['run_id'], config['worker_id'])
    else:
        store = WorkerStore(config.get('store_root'), config['run_id'], config['worker_id'])
    spec = config.get('spec') or {}
    name = config.get('provider_name')
    if 'provider' in spec and name and name not in ADAPTERS:
        adapter = make_adapter(name, config.get('profile_home'))
    else:
        adapter = _load_adapter(config.get('adapter'))
    profile_env = None
    if 'provider' in spec:
        profile = resolve_profile(spec['provider'], home=config.get('profile_home'),
                                  project_dir=config.get('cwd'))
        if profile['provider'] != config.get('provider_name'):
            raise ValueError('Worker profile provider changed before launch')
        executable = profile.get('executable') or adapter.build_launch_cmd('')[0]
        expected = resolve_safe_executable(executable, cwd=config.get('cwd'))
        if config['cmd'][0] != expected:
            raise ValueError('Worker executable changed before launch')
        profile_env = profile.get('env')
    final = run_supervisor(
        store,
        adapter,
        config['cmd'],
        config.get('prompt', ''),
        config.get('cwd'),
        config['attempt_id'],
        usage_root=config.get('usage_root'),
        provider_name=config.get('provider_name', ''),
        model=config.get('model', ''),
        poll_interval=config.get('poll_interval', 0.1),
        permission_timeout=config.get('permission_timeout', 300),
        live_permission=config.get('live_permission', False),
        read_only=spec.get('read_only', False), profile_env=profile_env,
    )
    return 0 if final.get('status') == COMPLETED else 1


if __name__ == '__main__':
    sys.exit(main())
