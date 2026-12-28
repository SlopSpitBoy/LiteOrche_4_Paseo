"""Portable worker locks, file updates and detached processes."""

import errno
import json
import os
from pathlib import Path
import shutil
import signal
import subprocess
import sys
import tempfile
import time

if os.name == 'nt':
    import msvcrt
else:
    import fcntl


def acquire_lock(path, blocking=False):
    """Return an open handle. Closing it releases the lock without unlinking it."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    handle = path.open('a+b')
    try:
        fd = handle.fileno()
        os.set_inheritable(fd, False)
        if os.name == 'nt':
            # Windows allows a byte-range lock beyond EOF, even on an empty file.
            handle.seek(0)
            while True:
                try:
                    msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
                    break
                except OSError as exc:
                    if exc.errno not in (errno.EACCES, errno.EAGAIN, errno.EDEADLK):
                        raise
                    if not blocking:
                        raise BlockingIOError(errno.EAGAIN, 'Lock busy', str(path)) from exc
                    time.sleep(0.05)
        else:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | (0 if blocking else fcntl.LOCK_NB))
            except OSError as exc:
                if exc.errno != errno.EACCES or blocking:
                    raise
                raise BlockingIOError(errno.EAGAIN, 'Lock busy', str(path)) from exc
        return handle
    except BaseException:
        handle.close()
        raise


def is_locked(path):
    try:
        with acquire_lock(path):
            return False
    except BlockingIOError:
        return True


def atomic_write_json(path, data):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = tempfile.NamedTemporaryFile(mode='w', encoding='utf-8', dir=path.parent, delete=False)
    try:
        with tmp:
            json.dump(data, tmp, ensure_ascii=False, allow_nan=False)
            tmp.write('\n')
        for attempt in range(6):
            try:
                os.replace(tmp.name, path)
                return
            except PermissionError:
                if os.name != 'nt' or attempt == 5:
                    raise
                time.sleep(0.02 * (attempt + 1))
    finally:
        Path(tmp.name).unlink(missing_ok=True)


def merge_env(base=None, overrides=None, *, case_insensitive=None, strip_git=False):
    """Return a new environment dict; never mutates the parent environment.

    With case_insensitive enabled (the default on Windows), override keys
    replace any existing key that differs only by case, avoiding duplicate
    PATH/Path entries in child processes.
    """
    if base is None:
        base = os.environ
    if case_insensitive is None:
        case_insensitive = os.name == 'nt'
    merged = {}
    for key, value in base.items():
        key = str(key)
        if strip_git and key.upper().startswith('GIT_'):
            continue
        merged[key] = str(value)
    for key, value in (overrides or {}).items():
        key = str(key)
        if strip_git and key.upper().startswith('GIT_'):
            continue
        if case_insensitive:
            folded = key.casefold()
            for existing in [item for item in merged if item.casefold() == folded]:
                del merged[existing]
        merged[key] = str(value)
    return merged


def clean_env(overrides=None, *, base=None, case_insensitive=None):
    """Merge overrides into a parent environment without any GIT_* variables."""
    return merge_env(base, overrides, case_insensitive=case_insensitive, strip_git=True)


def resolve_safe_executable(executable, cwd=None):
    """Only search absolute PATH entries, never the caller or target cwd."""
    name = os.fspath(executable)
    if not Path(name).is_absolute():
        if os.path.dirname(name) or name in ('', '.', '..'):
            raise ValueError('Relative executable paths are not allowed: ' + name)
        excluded = {Path.cwd().resolve()}
        if cwd is not None:
            excluded.add(Path(cwd).resolve())
        for folder in os.get_exec_path():
            if not Path(folder).is_absolute():
                continue
            folder_resolved = Path(folder).resolve()
            if folder_resolved in excluded:
                continue
            # Search each safe folder explicitly so Windows PATHEXT still applies.
            resolved = shutil.which(name, path=folder)
            if not resolved or not Path(resolved).is_absolute():
                continue
            parent = Path(resolved).parent.resolve()
            # Windows shutil.which may return a match from os.curdir instead.
            if parent != folder_resolved or parent in excluded:
                continue
            return resolved
        raise FileNotFoundError('Executable not found on safe PATH: ' + name)
    resolved = shutil.which(name)
    if resolved and Path(resolved).is_absolute():
        return resolved
    raise FileNotFoundError('Executable not found on safe PATH: ' + name)


def detached_popen_kwargs():
    if os.name == 'nt':
        return dict(close_fds=True, creationflags=(subprocess.DETACHED_PROCESS |
                                                  subprocess.CREATE_NEW_PROCESS_GROUP))
    return dict(close_fds=True, start_new_session=True)


def detached_popen(args, **kwargs):
    """Try to leave a Windows job, falling back if the job forbids it."""
    options = detached_popen_kwargs()
    if os.name == 'nt':
        flags = options['creationflags'] | subprocess.CREATE_BREAKAWAY_FROM_JOB
        try:
            return subprocess.Popen(args, close_fds=True, creationflags=flags, **kwargs)
        except PermissionError as exc:
            if exc.winerror != 5:
                raise
    return subprocess.Popen(args, **options, **kwargs)


def run_process_group(cmd, *, cwd, timeout, env=None, combine_output=False):
    """Capture a setup or verification command and stop its entire group on timeout."""
    if isinstance(cmd, list):
        if not cmd:
            raise ValueError('Expected a non-empty command')
        cmd = [resolve_safe_executable(cmd[0], cwd=cwd), *cmd[1:]]
    options = (dict(creationflags=subprocess.CREATE_NEW_PROCESS_GROUP) if os.name == 'nt'
               else dict(start_new_session=True))
    with subprocess.Popen(cmd, cwd=cwd, env=env, shell=isinstance(cmd, str),
                          stdout=subprocess.PIPE, encoding='utf-8', errors='replace',
                          stderr=subprocess.STDOUT if combine_output else subprocess.PIPE,
                          **options) as proc:
        try:
            stdout, stderr = proc.communicate(timeout=timeout)
        except BaseException:
            try:
                terminate_process_tree(proc.pid)
            except (OSError, ValueError, subprocess.SubprocessError):
                pass
            finally:
                if proc.poll() is None:
                    proc.kill()
            raise
        return subprocess.CompletedProcess(cmd, proc.returncode, stdout, stderr)


def terminate_process_tree(pid):
    """Terminate a detached group whose leader has the given PID."""
    if type(pid) is not int or pid <= 0:
        raise ValueError('Expected a positive PID')
    if os.name == 'nt':
        try:
            executable = resolve_safe_executable('taskkill')
        except (OSError, ValueError):
            return
        try:
            subprocess.run([executable, '/PID', str(pid), '/T', '/F'], check=True,
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        except OSError:
            return
        except subprocess.CalledProcessError as exc:
            if exc.returncode != 128:
                raise
        return
    try:
        os.killpg(pid, signal.SIGTERM)
        deadline = time.monotonic() + 0.5
        while time.monotonic() < deadline:
            time.sleep(0.05)
            os.killpg(pid, 0)
        os.killpg(pid, signal.SIGKILL)
    except ProcessLookupError:
        return
    except PermissionError:
        if sys.platform != 'darwin':
            raise
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return
        except PermissionError:
            pass
        # Signal 0 also sees unreaped zombies. Check without reaping the child.
        try:
            result = subprocess.run(['/bin/ps', '-p', str(pid), '-o', 'stat='],
                                    capture_output=True, text=True)
        except OSError:
            result = None
        if result is not None:
            if result.stdout.strip().startswith('Z'):
                return
            if result.returncode == 1:
                try:
                    os.kill(pid, 0)
                except ProcessLookupError:
                    return
        raise
