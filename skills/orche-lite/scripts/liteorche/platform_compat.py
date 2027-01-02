"""Portable worker locks, file updates and detached processes."""

import bisect
import errno
import functools
import json
import os
import re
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

PI_WAKE_ENV = 'LITEORCHE_PI_WAKE'


class ReadDenied(PermissionError):
    def __init__(self, path):
        super().__init__(errno.EACCES, 'Read access denied', str(path))


def readable_exists(path):
    """Only a missing file or parent counts as absent, even on Python 3.14+."""
    try:
        with path.open('rb'):
            return True
    except (FileNotFoundError, NotADirectoryError):
        return False
    except PermissionError as exc:
        raise ReadDenied(path) from exc


def read_utf8(path):
    try:
        return path.read_text(encoding='utf-8')
    except PermissionError as exc:
        raise ReadDenied(path) from exc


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


def env_value(env, key, default=None):
    """Read one environment variable; names ignore case only on Windows."""
    if env is None:
        env = os.environ
    if key in env:
        return env[key]
    if os.name != 'nt':
        return default
    folded = str(key).casefold()
    for name, value in env.items():
        if str(name).casefold() == folded:
            return value
    return default


def user_home(env=None):
    """Return the user's home directory, honoring an explicit environment overlay."""
    environ = os.environ if env is None else env
    platform_keys = ('USERPROFILE', 'HOME') if os.name == 'nt' else ('HOME', 'USERPROFILE')
    if env is not None:
        overridden = []
        for key in ('HOME', 'USERPROFILE'):
            value = env_value(environ, key)
            old = env_value(os.environ, key)
            if value and value != old:
                overridden.append((key, value))
        if len(overridden) == 1:
            return overridden[0][1]
    for key in platform_keys:
        value = env_value(environ, key)
        if value:
            return value
    return None


def expand_user(path, env=None):
    """Expand a leading ~ using the environment overlay instead of os.environ."""
    text = os.fspath(path)
    if text == '~' or text.startswith(('~/', '~\\')):
        home = user_home(env)
        if home:
            rest = text[2:]
            return os.path.join(os.fspath(home), rest) if rest else os.fspath(home)
    return os.path.expanduser(text)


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
    """Keep Git overrides and the coordinator's Pi signal out of workers."""
    env = merge_env(base, overrides, case_insensitive=case_insensitive, strip_git=True)
    env = {key: value for key, value in env.items()
           if key.upper() not in (PI_WAKE_ENV, 'LITEORCHE_WORKER')}
    env['LITEORCHE_WORKER'] = '1'
    if not any(key.upper() == 'PYTHONIOENCODING' for key in env):
        env['PYTHONIOENCODING'] = 'utf-8'
    if not any(key.upper() == 'PYTHONDONTWRITEBYTECODE' for key in env):
        env['PYTHONDONTWRITEBYTECODE'] = '1'
    return env


def _embedded_base(name=None):
    # Tests inject temporary roots; the environment switch also covers child processes.
    if 'unittest' in sys.modules or os.environ.get('LITEORCHE_DISABLE_EMBEDDED_CLI') == '1':
        return None
    if sys.platform == 'win32':
        local = os.environ.get('LOCALAPPDATA')
        return Path(local) if local else None
    if name == 'codex':
        return Path('/Applications')
    try:
        return Path.home()
    except RuntimeError:
        return None


def _embedded_candidates(name):
    if sys.platform not in ('darwin', 'win32') or name not in ('claude', 'codex'):
        return
    base = _embedded_base(name)
    if base is None or not base.is_absolute():
        return
    if sys.platform == 'win32' and name == 'codex':
        root = base / 'OpenAI/Codex/bin'
        builds = []
        try:
            for folder in root.iterdir():
                candidate = folder / 'codex.exe'
                try:
                    builds.append((candidate.stat().st_mtime_ns, folder.name, candidate))
                except OSError:
                    continue
        except OSError:
            return
        for _, _, candidate in sorted(builds, reverse=True):
            yield root, candidate
        return
    if name == 'codex':
        suffix = 'Contents/Resources/codex-cli/bin/codex'
        root = base / 'ChatGPT.app'
        yield root, root / suffix
        home = _embedded_base()
        if home is not None and home.is_absolute():
            root = home / 'Applications/ChatGPT.app'
            yield root, root / suffix
        return
    if sys.platform == 'win32':
        try:
            roots = [package / 'claude-code' for package in (base / 'Claude-Data').glob('claude_*')]
        except OSError:
            return
        suffix = 'claude.exe'
    else:
        roots = [base / 'Library/Application Support/Claude/claude-code']
        suffix = 'claude.app/Contents/MacOS/claude'
    versions = []
    for root in roots:
        try:
            for item in root.iterdir():
                if re.fullmatch(r'[0-9]+(?:\.[0-9]+){2}', item.name):
                    versions.append((tuple(map(int, item.name.split('.'))), item))
        except OSError:
            continue
    for _, version in sorted(versions, reverse=True):
        try:
            for build in sorted(version.iterdir()):
                yield version.parent, build / suffix
        except OSError:
            continue


def is_embedded_cli(name, executable):
    if not isinstance(executable, (str, os.PathLike)) or not executable:
        return False
    executable = os.fspath(executable)
    return any(str(path) == executable for _, path in _embedded_candidates(name))


def resolve_safe_executable(executable, cwd=None, env=None):
    """Search safe absolute PATH entries before known app locations."""
    name = os.fspath(executable)
    if not Path(name).is_absolute():
        if os.path.dirname(name) or name in ('', '.', '..'):
            raise ValueError('Relative executable paths are not allowed: ' + name)
        excluded = {Path.cwd().resolve()}
        if cwd is not None:
            excluded.add(Path(cwd).resolve())
        path_value = env_value(env, 'PATH')
        folders = (path_value.split(os.pathsep) if path_value is not None
                   else os.defpath.split(os.pathsep))
        for folder in folders:
            if not folder or not Path(folder).is_absolute():
                continue
            folder_resolved = Path(folder).resolve()
            if folder_resolved in excluded:
                continue
            # Search each safe folder explicitly so Windows PATHEXT still applies.
            resolved = shutil.which(name, path=folder)
            if not resolved:
                continue
            match = Path(resolved)
            if match.is_absolute() and match.parent.resolve() == folder_resolved:
                return resolved
            # Windows may search curdir first. Older Python versions do not
            # expand PATHEXT for absolute paths, so check the suffixes here.
            if sys.platform == 'win32':
                pathext = os.environ.get('PATHEXT') or '.COM;.EXE;.BAT;.CMD'
                suffixes = tuple(ext for ext in pathext.split(';') if ext and '/' not in ext and '\\' not in ext)
                if name.upper().endswith(tuple(ext.upper() for ext in suffixes)):
                    suffixes = ('',)
                for suffix in suffixes:
                    candidate = Path(folder) / (name + suffix)
                    if candidate.is_file() and os.access(candidate, os.X_OK):
                        return str(candidate)
        for root, candidate in _embedded_candidates(name):
            try:
                if not candidate.is_file() or not os.access(candidate, os.X_OK):
                    continue
                target = candidate.resolve(strict=True)
                if (target.is_relative_to(root.resolve(strict=True)) and target.parent not in excluded
                        and candidate.parent.resolve() not in excluded):
                    return str(candidate)
            except (OSError, RuntimeError):
                continue
        raise FileNotFoundError('Executable not found on safe PATH: ' + name)
    resolved = shutil.which(name)
    if resolved and Path(resolved).is_absolute():
        return resolved
    raise FileNotFoundError('Executable not found on safe PATH: ' + name)


def detached_popen_kwargs(no_window=False):
    if os.name == 'nt':
        console = subprocess.CREATE_NO_WINDOW if no_window else subprocess.DETACHED_PROCESS
        return dict(close_fds=True, creationflags=console | subprocess.CREATE_NEW_PROCESS_GROUP)
    return dict(close_fds=True, start_new_session=True)


def detached_popen(args, no_window=False, **kwargs):
    """Try to leave a Windows job, falling back if the job forbids it.

    ``no_window`` gives a Windows child a hidden console instead of none, so the
    console programs it starts do not open windows.
    """
    options = detached_popen_kwargs(no_window=no_window)
    if os.name == 'nt':
        flags = options['creationflags'] | subprocess.CREATE_BREAKAWAY_FROM_JOB
        try:
            return subprocess.Popen(args, close_fds=True, creationflags=flags, **kwargs)
        except PermissionError as exc:
            if exc.winerror != 5:
                raise
    return subprocess.Popen(args, **options, **kwargs)


class _WindowsJob:
    """Tracks descendants so they can be killed even after their parent has exited.

    taskkill cannot walk the tree of an exited parent. The job has no
    kill-on-close limit: closing it leaves running programs alone.
    """

    CREATE_SUSPENDED = 0x00000004

    def __init__(self):
        import ctypes
        from ctypes import wintypes
        self.kernel = ctypes.WinDLL('kernel32', use_last_error=True)
        self.ntdll = ctypes.WinDLL('ntdll')
        for function, argtypes, restype in (
                (self.kernel.CreateJobObjectW, (ctypes.c_void_p, wintypes.LPCWSTR),
                 wintypes.HANDLE),
                (self.kernel.AssignProcessToJobObject, (wintypes.HANDLE, wintypes.HANDLE),
                 wintypes.BOOL),
                (self.kernel.TerminateJobObject, (wintypes.HANDLE, wintypes.UINT),
                 wintypes.BOOL),
                (self.kernel.CloseHandle, (wintypes.HANDLE,), wintypes.BOOL),
                (self.ntdll.NtResumeProcess, (wintypes.HANDLE,), ctypes.c_long)):
            function.argtypes, function.restype = argtypes, restype
        self.assigned = False
        self.handle = self.kernel.CreateJobObjectW(None, None)
        if not self.handle:
            raise OSError('Cannot create a Windows job object')

    def start(self, proc):
        """Assign a suspended child to the job, then let it run."""
        handle = getattr(proc, '_handle', None)
        if handle is None:
            return
        # Assignment may be refused inside a restrictive outer job; run anyway.
        self.assigned = bool(self.kernel.AssignProcessToJobObject(self.handle, handle))
        if self.ntdll.NtResumeProcess(handle) < 0:
            raise OSError('Cannot resume the started process')

    def terminate(self):
        """Return False when the caller must fall back to another method."""
        return self.assigned and bool(self.kernel.TerminateJobObject(self.handle, 1))

    def close(self):
        self.kernel.CloseHandle(self.handle)


def _windows_job():
    try:
        return _WindowsJob()
    except (ImportError, AttributeError, OSError):
        return None


def run_process_group(cmd, *, cwd, timeout, env=None, combine_output=False):
    """Capture a setup or verification command and stop its entire group on timeout."""
    if isinstance(cmd, list):
        if not cmd:
            raise ValueError('Expected a non-empty command')
        if env is not None:
            cmd = [resolve_safe_executable(cmd[0], cwd=cwd, env=env), *cmd[1:]]
        else:
            cmd = [resolve_safe_executable(cmd[0], cwd=cwd), *cmd[1:]]
    options = (dict(creationflags=subprocess.CREATE_NEW_PROCESS_GROUP) if os.name == 'nt'
               else dict(start_new_session=True))
    job = _windows_job() if os.name == 'nt' else None
    if job is not None:
        options['creationflags'] |= job.CREATE_SUSPENDED
    try:
        with subprocess.Popen(cmd, cwd=cwd, env=env, shell=isinstance(cmd, str),
                              stdout=subprocess.PIPE, encoding='utf-8', errors='replace',
                              stderr=subprocess.STDOUT if combine_output else subprocess.PIPE,
                              **options) as proc:
            try:
                if job is not None:
                    job.start(proc)
                stdout, stderr = proc.communicate(timeout=timeout)
            except BaseException:
                try:
                    if job is None or not job.terminate():
                        terminate_process_tree(proc.pid)
                except (OSError, ValueError, subprocess.SubprocessError):
                    pass
                finally:
                    if proc.poll() is None:
                        try:
                            proc.kill()
                        except PermissionError:
                            if os.name != 'nt':
                                raise
                            # Windows: it is already being terminated.
                    if os.name == 'nt':
                        # A surviving descendant keeps the reader threads blocked, and
                        # closing a pipe they are reading would wait for it to exit.
                        proc.stdout = proc.stderr = None
                raise
            return subprocess.CompletedProcess(cmd, proc.returncode, stdout, stderr)
    finally:
        if job is not None:
            job.close()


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


_SECRET_KEY_SEGMENTS = frozenset((
    'KEY', 'TOKEN', 'SECRET', 'PASSWORD', 'PASSWD', 'PASS', 'PAT', 'JWT',
    'AUTH', 'CREDENTIAL', 'CREDENTIALS', 'PRIVATE', 'COOKIE', 'BEARER'))
_SECRET_KEY_SUFFIXES = ('KEY', 'TOKEN', 'SECRET', 'PASSWORD', 'PASSWD')
_NON_SECRET_KEY_SUFFIXES = (
    '_MODE', '_TYPE', '_METHOD', '_ENABLED', '_HOST', '_URL', '_PORT',
    '_DIR', '_PATH')
_SECRET_MIN_LENGTH = 4



def secret_values(env):
    values = set()
    for key, value in (env or {}).items():
        text = str(value)
        if len(text) < _SECRET_MIN_LENGTH:
            continue
        normalized = str(key).upper().replace('-', '_')
        if normalized.endswith(_NON_SECRET_KEY_SUFFIXES):
            continue
        segments = set(normalized.split('_'))
        if any(segment in _SECRET_KEY_SEGMENTS or segment.endswith(_SECRET_KEY_SUFFIXES)
               for segment in segments):
            values.add(text)
    return sorted(values, key=len, reverse=True)


_SPECIAL_RE = re.compile(r'[\\\r\n]')
_HEX_CHARS = frozenset('0123456789abcdefABCDEF')


def _is_incomplete_tail(text, index, length):
    if index >= length:
        return True
    if text[index] != '\\':
        return False
    end = index
    while end < length and text[end] == '\\':
        end += 1
    if end >= length:
        return True
    nxt = text[end]
    if nxt == 'u':
        remaining = length - end - 1
        if remaining < 4:
            return all(text[k] in _HEX_CHARS
                       for k in range(end + 1, length))
    elif nxt == 'x':
        remaining = length - end - 1
        if remaining < 2:
            return all(text[k] in _HEX_CHARS
                       for k in range(end + 1, length))
    return False


def _canonicalize(text, decode=True, incomplete_tail=False):
    """Return (canonical_text, segments) for one normalized view.

    With ``decode`` the view decodes escapes and drops other backslash runs.
    Without it every backslash is dropped and the following letters are kept.
    ``incomplete_tail`` ignores a cut escape at the very end for trailing
    fragments; it must be off for secrets and full matching.
    Segments map canonical slices back to original spans. A segment is
    (canon_start, canon_end, orig_start, orig_end, linear). ``None`` means
    the canonical text is identical to the original text.
    """
    if _SPECIAL_RE.search(text) is None:
        return text, None
    pieces = []
    segments = []
    canon_len = 0
    last_break = False
    pos = 0
    length = len(text)

    def emit_linear(start, end):
        nonlocal canon_len, last_break
        if start >= end:
            return
        pieces.append(text[start:end])
        segments.append((canon_len, canon_len + end - start, start, end, True))
        canon_len += end - start
        last_break = False

    def emit_special(char, orig_start, orig_end):
        nonlocal canon_len, last_break
        if char in '\r\n':
            char = '\n'
            if last_break:
                c0, c1, o0, _old_end, linear = segments[-1]
                segments[-1] = (c0, c1, o0, orig_end, linear)
                return
            last_break = True
        else:
            last_break = False
        pieces.append(char)
        segments.append((canon_len, canon_len + 1, orig_start, orig_end, False))
        canon_len += 1

    while pos < length:
        match = _SPECIAL_RE.search(text, pos)
        if match is None:
            emit_linear(pos, length)
            break
        index = match.start()
        if index > pos:
            emit_linear(pos, index)
        char = text[index]
        if char in '\r\n':
            end = index + 1
            while end < length and text[end] in '\r\n':
                end += 1
            emit_special('\n', index, end)
            pos = end
            continue
        # char is a backslash: consume the whole run first.
        end = index
        while end < length and text[end] == '\\':
            end += 1
        if not decode:
            pos = end
            continue
        if end >= length:
            # Lone trailing backslash run: ignored for comparison.
            pos = length
            break
        nxt = text[end]
        esc = nxt
        if esc in 'nr':
            emit_special('\n', index, end + 1)
            pos = end + 1
            continue
        if esc == 't':
            emit_special('\t', index, end + 1)
            pos = end + 1
            continue
        if esc == 'u':
            hexpart = text[end + 1:end + 5]
            if len(hexpart) == 4 and all(c in _HEX_CHARS for c in hexpart):
                codepoint = int(hexpart, 16)
                escape_end = end + 5
                combined = False
                if 0xD800 <= codepoint <= 0xDBFF:
                    second = escape_end
                    while second < length and text[second] == '\\':
                        second += 1
                    if (second > escape_end and second + 5 <= length
                            and text[second] == 'u'):
                        low_hex = text[second + 1:second + 5]
                        if (len(low_hex) == 4
                                and all(c in _HEX_CHARS for c in low_hex)):
                            low = int(low_hex, 16)
                            if 0xDC00 <= low <= 0xDFFF:
                                codepoint = (0x10000
                                             + ((codepoint - 0xD800) << 10)
                                             + (low - 0xDC00))
                                escape_end = second + 5
                                combined = True
                    if (incomplete_tail and not combined
                            and _is_incomplete_tail(text, escape_end, length)):
                        # Cut between surrogate halves: incomplete escape.
                        pos = length
                        break
                emit_special(chr(codepoint), index, escape_end)
                pos = escape_end
                continue
            if incomplete_tail:
                remaining = length - end - 1
                if remaining < 4 and all(text[k] in _HEX_CHARS
                                         for k in range(end + 1, length)):
                    # Incomplete trailing \u escape: ignore for comparison.
                    pos = length
                    break
        elif esc == 'x':
            hexpart = text[end + 1:end + 3]
            if len(hexpart) == 2 and all(c in _HEX_CHARS for c in hexpart):
                emit_special(chr(int(hexpart, 16)), index, end + 3)
                pos = end + 3
                continue
            if incomplete_tail:
                remaining = length - end - 1
                if remaining < 2 and all(text[k] in _HEX_CHARS
                                         for k in range(end + 1, length)):
                    # Incomplete trailing \x escape: ignore for comparison.
                    pos = length
                    break
        # Any other backslash run is dropped; the next character is copied.
        pos = end
    return ''.join(pieces), segments


def _segment_index(ends, index):
    return bisect.bisect_right(ends, index)


def _orig_start(segments, ends, index):
    if segments is None:
        return index
    c0, _c1, o0, _o1, linear = segments[_segment_index(ends, index)]
    return o0 + index - c0 if linear else o0


def _orig_end(segments, ends, index):
    if segments is None:
        return index + 1
    c0, _c1, o0, o1, linear = segments[_segment_index(ends, index)]
    return o0 + index - c0 + 1 if linear else o1


def _full_ranges(view, segments, secrets):
    ends = None
    if segments is not None:
        ends = [segment[1] for segment in segments]
    ranges = []
    for secret in secrets:
        search_from = 0
        while True:
            found = view.find(secret, search_from)
            if found < 0:
                break
            ranges.append((_orig_start(segments, ends, found),
                           _orig_end(segments, ends,
                                     found + len(secret) - 1)))
            search_from = found + 1
    return ranges


def _trailing_range(text, view, segments, secrets):
    if not secrets:
        return None
    ends = None
    if segments is not None:
        ends = [segment[1] for segment in segments]
    max_length = len(secrets[0])
    tail_length = min(len(view), max_length)
    if tail_length < _SECRET_MIN_LENGTH:
        return None
    tail_start = len(view) - tail_length
    tail = view[tail_start:]
    best_index = None
    for secret in secrets:
        limit = min(len(secret), tail_length)
        for size in range(limit, _SECRET_MIN_LENGTH - 1, -1):
            if tail.endswith(secret[:size]):
                candidate = tail_start + tail_length - size
                if best_index is None or candidate < best_index:
                    best_index = candidate
                break
    if best_index is None:
        return None
    return (_orig_start(segments, ends, best_index), len(text))


@functools.lru_cache(maxsize=32)
def _literal_pattern(secrets):
    tokens = sorted(set(secrets) | {'[REDACTED]'}, key=len, reverse=True)
    return re.compile('|'.join(re.escape(token) for token in tokens))


def redact_literal(value, secrets, keep_keys=()):
    """Baseline literal redaction used for data saved by the supervisor."""
    if not secrets:
        return value
    secrets_key = tuple(sorted(set(secrets)))
    pattern = _literal_pattern(secrets_key)

    def scrub(item):
        if isinstance(item, str):
            return pattern.sub('[REDACTED]', item)
        if isinstance(item, dict):
            return {key: scrub(val) for key, val in item.items()}
        if isinstance(item, list):
            return [scrub(val) for val in item]
        return item

    if isinstance(value, dict):
        return {key: (item if key in keep_keys else scrub(item))
                for key, item in value.items()}
    return scrub(value)


@functools.lru_cache(maxsize=32)
def _secret_views(secrets):
    literal = []
    decoded = []
    free = []
    seen_literal = set()
    seen_decoded = set()
    seen_free = set()
    for raw in secrets:
        core = raw.strip('\r\n')
        if len(core.strip()) < _SECRET_MIN_LENGTH:
            continue
        if core not in seen_literal:
            seen_literal.add(core)
            literal.append(core)
        decoded_form, _segments = _canonicalize(core)
        decoded_form = decoded_form.strip('\r\n')
        if (len(decoded_form.strip()) >= _SECRET_MIN_LENGTH
                and decoded_form not in seen_decoded):
            seen_decoded.add(decoded_form)
            decoded.append(decoded_form)
        free_form, _segments = _canonicalize(core, decode=False)
        free_form = free_form.strip('\r\n')
        if (len(free_form.strip()) >= _SECRET_MIN_LENGTH
                and free_form not in seen_free):
            seen_free.add(free_form)
            free.append(free_form)
    literal.sort(key=len, reverse=True)
    decoded.sort(key=len, reverse=True)
    free.sort(key=len, reverse=True)
    return tuple(literal), tuple(decoded), tuple(free)


def _redact_text(text, views, mask_trailing):
    literal, decoded, free = views
    ranges = []
    if literal:
        ranges.extend(_full_ranges(text, None, literal))
        if mask_trailing:
            found = _trailing_range(text, text, None, literal)
            if found is not None:
                ranges.append(found)
    if decoded:
        view, segments = _canonicalize(text)
        ranges.extend(_full_ranges(view, segments, decoded))
        if mask_trailing:
            cut_view, cut_segments = _canonicalize(
                text, incomplete_tail=True)
            found = _trailing_range(text, cut_view, cut_segments, decoded)
            if found is not None:
                ranges.append(found)
    if free:
        view, segments = _canonicalize(text, decode=False)
        ranges.extend(_full_ranges(view, segments, free))
        if mask_trailing:
            found = _trailing_range(text, view, segments, free)
            if found is not None:
                ranges.append(found)
    if not ranges:
        return text
    ranges.sort()
    merged = []
    for start, end in ranges:
        if merged and start < merged[-1][1]:
            if end > merged[-1][1]:
                merged[-1] = (merged[-1][0], end)
        else:
            merged.append((start, end))
    parts = []
    last = 0
    for start, end in merged:
        if start > last:
            parts.append(text[last:start])
        parts.append('[REDACTED]')
        last = end
    if last < len(text):
        parts.append(text[last:])
    return ''.join(parts)


def redact(value, secrets, keep_keys=(), mask_trailing=False):
    if not secrets:
        return value
    key = tuple(sorted(set(secrets)))
    views = _secret_views(key)

    def scrub(item):
        if isinstance(item, str):
            if not any(views):
                return item
            return _redact_text(item, views, mask_trailing)
        if isinstance(item, dict):
            return {key: scrub(val) for key, val in item.items()}
        if isinstance(item, list):
            return [scrub(val) for val in item]
        return item

    if isinstance(value, dict):
        return {key: (item if key in keep_keys else scrub(item))
                for key, item in value.items()}
    return scrub(value)
