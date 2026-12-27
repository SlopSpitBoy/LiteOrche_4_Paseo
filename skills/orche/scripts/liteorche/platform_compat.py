"""Portable worker locks, file updates and detached processes."""

import errno
import json
import os
from pathlib import Path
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


def terminate_process_tree(pid):
    """Terminate a detached group whose leader has the given PID."""
    if type(pid) is not int or pid <= 0:
        raise ValueError('Expected a positive PID')
    if os.name == 'nt':
        try:
            subprocess.run(['taskkill', '/PID', str(pid), '/T', '/F'], check=True)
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
        result = subprocess.run(['/bin/ps', '-p', str(pid), '-o', 'stat='],
                                capture_output=True, text=True)
        if result.stdout.strip().startswith('Z'):
            return
        if result.returncode == 1:
            try:
                os.kill(pid, 0)
            except ProcessLookupError:
                return
        raise
