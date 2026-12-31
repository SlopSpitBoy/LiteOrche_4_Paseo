"""Per-worker state, single-writer event log and permission mailbox."""

from collections import deque
import json
import os
from pathlib import Path
import re
import sys
import time

from .platform_compat import (acquire_lock, atomic_write_json, env_value, expand_user,
                              resolve_safe_executable)
from .profiles import ProfileError, _parse_spec, load_providers, resolve_profile
from .providers import AgyAdapter, ClaudeAdapter, CodexAdapter, GeminiAdapter, PiAdapter
from .providers.generic import GenericAdapter

ADAPTERS = {'claude': ClaudeAdapter, 'codex': CodexAdapter,
            'pi': PiAdapter, 'gemini': GeminiAdapter, 'agy': AgyAdapter}

_READ_ONLY_MODES = ('read-only', 'readonly', 'read_only', 'plan')


def make_adapter(provider, home=None):
    """Built-in adapter, or one built from the user-global ``providers`` spec."""
    if provider in ADAPTERS:
        return ADAPTERS[provider]()
    specs = load_providers(home)
    if provider not in specs:
        raise ProfileError('Unsupported provider: ' + str(provider))
    return GenericAdapter(provider, specs[provider])


STARTING = 'STARTING'
RUNNING = 'RUNNING'
WAITING_PERMISSION = 'WAITING_PERMISSION'
RETRY_WITH_APPROVAL = 'RETRY_WITH_APPROVAL'
WAITING_INPUT = 'WAITING_INPUT'
COMPLETED = 'COMPLETED'
FAILED = 'FAILED'
CANCELLED = 'CANCELLED'
CRASHED = 'CRASHED'
TERMINAL_STATES = frozenset((COMPLETED, FAILED, CANCELLED, CRASHED, RETRY_WITH_APPROVAL))


class ScopedHome:
    """Internal carrier for a home path plus an explicit environment mapping."""

    def __init__(self, home=None, env=None):
        self.home = home
        self.env = env


def runtime_root(root=None, *, home=None, env=None):
    if root is None:
        if isinstance(home, ScopedHome):
            if env is None:
                env = home.env
            home = home.home
        environ = os.environ if env is None else env
        if home is not None:
            root = os.path.join(expand_user(home, environ), '.liteorche')
        else:
            configured = env_value(environ, 'LITEORCHE_HOME')
            if configured:
                root = configured
            else:
                user_home = expand_user('~', environ)
                root = os.path.join(user_home, '.liteorche')
        return Path(expand_user(root, environ))
    return Path(expand_user(root, os.environ if env is None else env))


def _path_writable(path):
    """True when path or its nearest existing parent is writable."""
    current = Path(path).expanduser()
    try:
        while not current.exists() and current != current.parent:
            current = current.parent
        return current.exists() and os.access(current, os.W_OK)
    except OSError:
        return False


def preflight_environment(roster=None, *, home=None):
    """Offline environment checks without spawning subprocesses."""
    warnings = []
    root = runtime_root(home=home)
    if not _path_writable(root):
        warnings.append(
            f'Runtime directory is not writable: {root} '
            '(check permissions or set LITEORCHE_HOME)')
    if isinstance(roster, dict) and any(
            isinstance(entry, dict) and entry.get('provider') == 'pi'
            for entry in roster.values()):
        pi_dir = (os.environ.get('PI_CODING_AGENT_SESSION_DIR')
                  or os.environ.get('PI_CODING_AGENT_DIR')
                  or str(Path.home() / '.pi' / 'agent'))
        if not _path_writable(pi_dir):
            warnings.append(
                f'Pi agent directory is not writable: {pi_dir} '
                '(check permissions or set PI_CODING_AGENT_DIR)')
    if sys.platform == 'darwin':
        from .watch import _mac_start_time
        if _mac_start_time(os.getpid()) is None:
            warnings.append(
                'Process start time is unavailable via libproc; '
                'stale-PID checks may be degraded')
    elif sys.platform.startswith('linux'):
        stat_path = Path(f'/proc/{os.getpid()}/stat')
        if not stat_path.exists():
            warnings.append(
                f'Process start time is unavailable ({stat_path} missing); '
                'stale-PID checks may be degraded')
    return warnings


def is_read_only(spec):
    return bool(spec.get('read_only') or spec.get('cmd') == 'ask' or
                spec.get('kind') in ('ask', 'review', 'rev2') or
                spec.get('mode') in ('read-only', 'readonly', 'read_only') or
                (spec.get('provider') == 'agy' and spec.get('mode') == 'plan'))


_AGY_MODES = ('accept-edits', 'auto', 'plan')
_AGY_SAFE_VALUE_OPTIONS = frozenset(('model', 'effort', 'print-timeout', 'log-file'))
_AGY_SAFE_BOOL_OPTIONS = frozenset(('disable-slash-commands', 'no-server', 'sandbox'))


_AGY_NO_SHELL_NOTE = (
    'Do not run any shell or terminal command: it will be denied and fail this task. '
    'Use only the file tools. Skip any check that needs a command and say it was not run.\n\n')
_AGY_WRITE_CHECK_NOTE = (
    'If the reply format asks for verification, verify by reading the changed files: '
    'report pass when they are correct, and state in Checks that no command was run.\n\n')


def _agy_arg_modes(args):
    modes = []
    i = 0
    while i < len(args):
        arg = args[i]
        if not isinstance(arg, str) or not arg.startswith('-'):
            i += 1
            continue
        body = arg[2:] if arg.startswith('--') else arg[1:]
        name, sep, value = body.partition('=')
        if name == 'mode':
            if sep:
                modes.append(value)
                i += 1
            elif i + 1 < len(args):
                modes.append(args[i + 1])
                i += 2
            else:
                i += 1
        elif name in _AGY_SAFE_VALUE_OPTIONS and not sep:
            i += 2
        else:
            i += 1
    return modes


def _agy_validate_args(args, allow_dangerous):
    """Accept only known safe agy options; reject single/double dash and = forms alike."""
    i = 0
    while i < len(args):
        arg = args[i]
        if not isinstance(arg, str) or not arg.startswith('-') or arg == '--':
            raise ProfileError('Unsafe profile argument in agy profile')
        body = arg[2:] if arg.startswith('--') else arg[1:]
        if not body or body.startswith('-'):
            raise ProfileError('Unsafe profile argument in agy profile')
        name, sep, value = body.partition('=')
        if name == 'dangerously-skip-permissions':
            if not allow_dangerous:
                raise ProfileError('Dangerous permission mode requires global opt-in')
            if sep and value.lower() not in ('true', 'false', '1', '0'):
                raise ProfileError('Unsafe profile argument in agy profile')
            i += 1
            continue
        if name == 'mode':
            if not sep:
                if i + 1 >= len(args):
                    raise ProfileError('Unsafe profile argument in agy profile')
                value = args[i + 1]
                i += 2
            else:
                i += 1
            if value not in _AGY_MODES:
                raise ProfileError('Unsupported agy mode: ' + str(value))
            continue
        if name in _AGY_SAFE_BOOL_OPTIONS:
            if sep and value.lower() not in ('true', 'false', '1', '0'):
                raise ProfileError('Unsafe profile argument in agy profile')
            i += 1
            continue
        if name in _AGY_SAFE_VALUE_OPTIONS:
            if not sep:
                if i + 1 >= len(args):
                    raise ProfileError('Unsafe profile argument in agy profile')
                value = args[i + 1]
                i += 2
            else:
                i += 1
            if not isinstance(value, str) or not value or value.startswith('-'):
                raise ProfileError('Unsafe profile argument in agy profile')
            continue
        raise ProfileError('Unsafe profile argument in agy profile')


def _read_only_extra(provider, profile, session, home=None):
    """Return provider arguments that enforce read-only mode, or raise ProfileError."""
    if provider not in ADAPTERS:
        if 'read_only_args' not in make_adapter(provider, home).spec:
            raise ProfileError('Cannot enforce read-only mode for ' + provider)
        # Unknown CLI flags could override read_only_args, so none are accepted.
        if profile.get('args'):
            raise ProfileError('Unsafe profile argument in read-only mode')
        return []
    extra = list(profile.get('args') or [])
    profile_extra = list(extra)
    if '--' in extra:
        raise ProfileError('Read-only profiles cannot end option parsing with --')
    if provider == 'claude':
        blocked = ('--dangerously-skip-permissions', '--allow-dangerously-skip-permissions',
                   '--mcp-config', '--permission-mode', '--permission-prompt-tool',
                   '--allowedTools', '--allowed-tools', '--settings', '--add-dir',
                   '--tools', '--setting-sources', '--plugin-dir')
        extra.extend(['--tools', 'Read,Grep,Glob', '--strict-mcp-config',
                      '--permission-prompts', 'none'])
    elif provider == 'codex':
        blocked = ('--dangerously-bypass-approvals-and-sandbox', '--yolo', '--full-auto',
                   '--add-dir', '--profile', '-p', '-a', '--ask-for-approval')
        if any('sandbox_mode' in arg or 'approval_policy' in arg for arg in extra):
            raise ProfileError('Read-only Codex profiles cannot override security settings')
        cleaned = []
        i = 0
        while i < len(extra):
            arg = extra[i]
            if arg in ('--sandbox', '-s'):
                i += 2
                continue
            if arg.startswith('--sandbox=') or (arg.startswith('-s') and len(arg) > 2):
                i += 1
                continue
            cleaned.append(arg)
            i += 1
        extra = cleaned
        extra.extend(['-c', 'sandbox_mode=read-only'] if session else ['--sandbox', 'read-only'])
    elif provider == 'pi':
        blocked = ('--extension', '-e')
        extra.extend(['--no-mcp', '--tools', 'read,grep,find,ls'])
    elif provider == 'agy':
        # Plan mode is a best-effort restriction: user allow rules can still apply.
        _agy_validate_args(profile_extra, False)
        if any(mode != 'plan' for mode in _agy_arg_modes(profile_extra)):
            raise ProfileError('Unsafe profile argument in read-only mode')
        blocked = ('--dangerously-skip-permissions', '-dangerously-skip-permissions')
    else:
        raise ProfileError('Cannot enforce read-only mode for ' + provider)
    if any(arg.split('=', 1)[0] in blocked for arg in profile_extra) or (
            provider == 'codex' and any(arg.startswith('-a') for arg in profile_extra)):
        raise ProfileError('Unsafe profile argument in read-only mode')
    return extra


def validate_read_only_profile(provider, profile, home=None):
    """Raise ProfileError unless read-only mode can be enforced for this provider/profile."""
    _read_only_extra(provider, profile, session=False, home=home)


# Provider option and value for each global permission choice. pi and generic
# providers have no such switch.
_PERMISSION_OPTIONS = {
    'claude': ('permission_mode', {'ask': 'default', 'auto': 'auto', 'bypass': 'bypassPermissions'}),
    'codex': ('sandbox', {'ask': 'workspace-write', 'auto': 'workspace-write',
                          'bypass': 'danger-full-access'}),
    'gemini': ('approval_mode', {'ask': 'default', 'auto': 'auto_edit', 'bypass': 'yolo'}),
    'agy': ('skip_permissions', {'ask': False, 'auto': False, 'bypass': True}),
}
_PERMISSION_FLAGS = {
    'claude': ('--permission-mode', '--dangerously-skip-permissions',
               '--allow-dangerously-skip-permissions'),
    'codex': ('--sandbox', '--full-auto', '--yolo', '--dangerously-bypass-approvals-and-sandbox',
              '--ask-for-approval', '--profile', '--approve-for-me', '--approvals-reviewer'),
    'gemini': ('--approval-mode', '--yolo', '-y', '--sandbox', '-s'),
    'agy': ('--mode', '-mode', '--sandbox', '-sandbox',
            '--dangerously-skip-permissions', '-dangerously-skip-permissions'),
}


def has_permission_setting(provider, profile):
    """True when the profile itself chooses permissions, by key or CLI flag."""
    if profile.get('permission_explicit'):
        return True
    for arg in profile.get('args') or []:
        if arg.split('=', 1)[0] in _PERMISSION_FLAGS.get(provider, ()):
            return True
        if provider == 'codex' and (arg.startswith(('-s', '-a', '-p'))
                                    or 'sandbox_mode' in arg or 'approval_policy' in arg):
            return True
    return False


def permission_notice(steps, profile_home=None):
    """Tell a user with no stored choice how to set one, once before launching.

    ``steps`` holds (provider spec, cwd, step mode) of pending implementation steps.
    """
    for name, cwd, mode in steps:
        if mode:
            continue
        try:
            profile = resolve_profile(name, home=profile_home, project_dir=cwd)
        except (ProfileError, OSError, ValueError, KeyError, TypeError):
            continue  # The launch itself reports configuration errors.
        provider = profile['provider']
        if (provider in _PERMISSION_OPTIONS and profile['global_permissions'] is None
                and not has_permission_setting(provider, profile)):
            sys.stderr.write(
                'Notice: worker permissions are not set, so workers may stop on commands. '
                'Set them once (ask, auto or bypass; bypass is recommended; destructive commands run without confirmation): '
                + permissions_command('auto') + '\n')
            return


def permissions_command(choice):
    """The init command that works for this installation."""
    name = Path(sys.argv[0]).stem
    if name == 'orche':
        return f'orche init --permissions {choice}'
    helper = Path(__file__).resolve().parents[1] / 'orche_helper.py'
    if helper.is_file() and name != 'liteorche':
        python = 'python' if os.name == 'nt' else 'python3'
        return f'{python} "{helper}" init --permissions {choice}'
    return f'liteorche init --permissions {choice}'


def prepare_launch(store, attempt, prompt, spec, session=None, retry_of=None, sandbox=None,
                   *, read_only=False, profile=None, profile_home=None, home=None, env=None):
    """Build a serializable launch record. Only the supervisor loads worker secrets."""
    cwd = str(Path(spec.get('cwd') or '.').resolve(strict=True))
    if profile_home is not None:
        profile_home = str(Path(profile_home).expanduser().resolve())
    if profile is None:
        profile = resolve_profile(spec['provider'], home=profile_home, project_dir=cwd)
    else:
        profile = dict(profile)
        _, inline_model = _parse_spec(spec['provider'])
        if inline_model and not profile.get('model'):
            profile['model'] = inline_model
    provider = profile['provider']
    adapter = make_adapter(provider, profile_home)
    generic = provider not in ADAPTERS
    mode = spec.get('mode')
    if generic:
        modes = [value for value in (mode, sandbox, profile.get('mode'), profile.get('sandbox'),
                                     profile.get('permission_mode'), profile.get('approval_mode'))
                 if value not in (None, '', 'default', 'workspace-write')]
        if any(value not in _READ_ONLY_MODES for value in modes):
            raise ProfileError('Unsupported mode for generic provider: ' + provider)
        read_only = bool(read_only or modes)
    read_only = bool(read_only or is_read_only(spec) or (provider == 'pi' and mode == 'plan') or
                     (provider == 'agy' and (
                         mode == 'plan' or profile.get('mode') == 'plan'
                         or 'plan' in _agy_arg_modes(profile.get('args') or []))) or
                     (provider == 'codex' and (sandbox or mode or profile.get('sandbox')) == 'read-only'))
    if read_only:
        if sandbox and sandbox != 'read-only':
            raise ProfileError('Cannot elevate a read-only session')
        mode = 'read-only'
    live = adapter.capabilities.supports_live_permission and not read_only
    options = dict(model=profile.get('model'), live_permission=live,
                   effort=spec.get('thinking') or profile.get('effort') or profile.get('thinking'))
    choice = profile.get('global_permissions')
    if choice == 'bypass' and profile.get('dangerous_refused'):
        choice = None  # The profile's own allow_dangerous: false wins.
    allow_dangerous = bool(profile.get('allow_dangerous')) or choice == 'bypass'
    extra = list(profile.get('args') or [])
    profile_extra = list(extra)
    if read_only:
        extra = _read_only_extra(provider, profile, session, profile_home)
        if provider == 'agy':
            options['mode'] = 'plan'
    elif generic:
        pass
    elif provider == 'codex':
        options['sandbox'] = sandbox or mode or profile.get('sandbox')
    elif provider == 'gemini':
        options['approval_mode'] = mode or profile.get('approval_mode')
        options['sandbox'] = profile.get('sandbox')
    elif provider == 'agy':
        requested = mode or profile.get('mode') or 'auto'
        if requested == 'default':
            requested = 'auto'
        if requested not in _AGY_MODES:
            raise ProfileError('Unsupported agy mode: ' + str(requested))
        options['mode'] = requested
        _agy_validate_args(
            profile_extra,
            allow_dangerous)
    else:
        options['permission_mode'] = mode or profile.get('permission_mode')
    if (choice and provider in _PERMISSION_OPTIONS and not (read_only or mode or sandbox)
            and not has_permission_setting(provider, profile)):
        key, values = _PERMISSION_OPTIONS[provider]
        options[key] = values[choice]
    if generic:
        options['read_only'] = read_only
        options.pop('permission_mode', None)
    if provider == 'pi':
        options['thinking'] = options['effort']
    if not allow_dangerous and (
            options.get('sandbox') == 'danger-full-access'
            or options.get('approval_mode') == 'yolo'
            or options.get('permission_mode') == 'bypassPermissions'):
        raise ProfileError('Dangerous permission mode requires global opt-in')
    if provider == 'agy' and options['mode'] != 'auto':
        # Headless agy denies shell commands, and any denial fails the whole worker.
        note = _AGY_NO_SHELL_NOTE
        if options['mode'] == 'accept-edits':
            note += _AGY_WRITE_CHECK_NOTE
        prompt = note + prompt
    try:
        if session:
            if not adapter.capabilities.supports_resume:
                raise ProfileError('Provider does not support resume: ' + provider)
            cmd = adapter.build_resume_cmd(session, prompt, **options)
        else:
            cmd = adapter.build_launch_cmd(prompt, **options)
    except ValueError as exc:
        if provider == 'agy' or generic:
            raise ProfileError(str(exc)) from exc
        raise
    exe = profile.get('executable') or cmd[0]
    try:
        cmd[0] = resolve_safe_executable(exe, cwd=cwd, env=env)
    except TypeError:
        # Compatibility with single-arg mocks of resolve_safe_executable.
        cmd[0] = resolve_safe_executable(exe)
    pos = len(cmd) - (provider == 'codex')
    cmd[pos:pos] = extra
    store_root = getattr(store, 'root', None)
    if store_root is None:
        store_root = runtime_root(home=home, env=env)
    root = str(Path(store_root).resolve())
    # What the worker may do, comparable between a launch and its resume.
    permissions = dict(granted=sandbox, args=profile_extra, read_only=read_only, live=live,
                       allow_dangerous=allow_dangerous, options={
                           key: options.get(key) for key in (
                               'sandbox', 'permission_mode', 'approval_mode', 'mode',
                               'skip_permissions')})
    return dict(run_id=store.run_id, worker_id=store.worker_id, attempt_id=attempt,
                permissions=permissions,
                store_root=root, usage_root=root, profile_home=profile_home,
                provider_name=provider, model=options['model'],
                adapter=type(adapter).__module__ + ':' + type(adapter).__name__, cmd=cmd,
                cwd=cwd, prompt=prompt, live_permission=live, retry_of=retry_of,
                spec=dict(provider=spec['provider'], cwd=cwd, mode=mode, read_only=read_only,
                          thinking=spec.get('thinking'), title=spec.get('title'),
                          step_id=spec.get('step_id'),
                          **{k: spec[k] for k in ('step_title', 'phase', 'allow') if k in spec}))


def _component(value):
    if not re.fullmatch(r'[A-Za-z0-9_-][A-Za-z0-9_.-]*', value) or value.endswith('.'):
        raise ValueError('Invalid identifier')
    return value


def _read_json(path):
    for attempt in range(6):
        try:
            with path.open(encoding='utf-8') as stream:
                return json.load(stream)
        except PermissionError:
            if os.name != 'nt' or attempt == 5:
                raise
            time.sleep(0.02 * (attempt + 1))


def read_record(path):
    """A request record, or None if it is missing, unreadable or malformed."""
    try:
        record = _read_json(path)
    except (OSError, ValueError):
        return None
    valid = (isinstance(record, dict) and 'attempt_id' in record
             and isinstance(record.get('consumed'), bool) and isinstance(record.get('data'), dict)
             and all(isinstance(record.get(key), str) for key in ('run_id', 'worker_id', 'req_id'))
             # Paths are built from the expected ID, so this also rejects another request's.
             and path.name == 'perm-' + record['req_id'] + '.req.json')
    return record if valid else None


class WorkerStore:
    def __init__(self, root, run_id, worker_id, *, home=None, env=None):
        self.run_id = _component(run_id)
        self.worker_id = _component(worker_id)
        self.root = runtime_root(root, home=home, env=env)
        self.worker_dir = self.root / 'runs' / run_id / 'workers' / worker_id
        self.state_path = self.worker_dir / 'state.json'
        self._state_lock = self.worker_dir / 'state.lock'
        self.events_path = self.worker_dir / 'events.jsonl'
        self.lock_path = self.worker_dir / 'worker.lock'
        self.control_dir = self.worker_dir / 'control'
        self.control_dir.mkdir(parents=True, exist_ok=True)
        self._control_lock = self.control_dir / 'control.lock'

    def write_state(self, state):
        """Replace the full snapshot. Session and attempt IDs have independent lifetimes."""
        with acquire_lock(self._state_lock, blocking=True):
            self._replace_state(state)

    def update_state(self, mutator):
        """Atomically apply a snapshot transform. None leaves the state unchanged."""
        with acquire_lock(self._state_lock, blocking=True):
            current = self.read_state()
            updated = mutator(current.copy())
            if updated is None:
                return current
            if current.get('status') in TERMINAL_STATES and not (
                    updated.get('status') == STARTING and
                    updated.get('attempt_id') != current.get('attempt_id')):
                return current
            if updated.get('attempt_id') == current.get('attempt_id') and 'read_only' in current:
                updated['read_only'] = current['read_only']
            return self._replace_state(updated)

    def _replace_state(self, state):
        snapshot = {'session_id': None, 'attempt_id': None, **state,
                    'run_id': self.run_id, 'worker_id': self.worker_id}
        if not snapshot.get('status'):
            raise ValueError('Missing worker status')
        if snapshot['status'] == STARTING and snapshot['attempt_id']:
            launch = self.worker_dir / ('launch-' + _component(snapshot['attempt_id']) + '.json')
            if launch.is_file():
                snapshot['read_only'] = is_read_only(_read_json(launch).get('spec', {}))
        atomic_write_json(self.state_path, snapshot)
        return snapshot

    def read_state(self):
        try:
            return _read_json(self.state_path)
        except FileNotFoundError:
            return {}

    def append_event(self, event_dict):
        line = json.dumps(event_dict, ensure_ascii=False, allow_nan=False)
        with self.events_path.open('a+b') as stream:
            if stream.seek(0, os.SEEK_END):
                stream.seek(-1, os.SEEK_END)
                if stream.read(1) != b'\n':
                    stream.write(b'\n')
            stream.write((line + '\n').encode('utf-8'))

    def read_events(self, tail=None):
        try:
            with self.events_path.open('rb') as stream:
                # An active writer may not have finished the final record yet.
                events = deque(maxlen=tail)
                for line in stream:
                    if line.endswith(b'\n'):
                        try:
                            events.append(json.loads(line))
                        except (json.JSONDecodeError, UnicodeDecodeError):
                            continue
                return list(events)
        except FileNotFoundError:
            return []

    def check_liveness(self):
        """Return effective status without writing over a restarting worker."""
        try:
            lock = acquire_lock(self.lock_path)
        except BlockingIOError:
            return self.read_state().get('status')
        with lock:
            status = self.read_state().get('status')
            if status in (None, WAITING_INPUT) or status in TERMINAL_STATES:
                return status
            return CRASHED

    def _paths(self, binding):
        directory = self.control_dir
        if binding['attempt_id'] is not None:
            directory /= _component(binding['attempt_id'])
        prefix = 'perm-' + _component(binding['req_id'])
        return (directory / (prefix + '.req.json'),
                directory / (prefix + '.res.json'))

    def _binding(self, req_id):
        return dict(run_id=self.run_id, worker_id=self.worker_id, req_id=req_id,
                    attempt_id=self.read_state().get('attempt_id'))

    @staticmethod
    def _validate(record, binding):
        if not binding.items() <= record.items():
            raise ValueError('Permission binding mismatch')

    def write_permission_request(self, req_id, data):
        with acquire_lock(self._control_lock, blocking=True):
            binding = self._binding(req_id)
            req, res = self._paths(binding)
            if req.exists() or res.exists():
                raise FileExistsError('Permission ID already used')
            atomic_write_json(req, dict(binding, data=data, consumed=False,
                                        raw_request_id=data.get('raw_request_id', req_id)))

    def write_permission_response(self, req_id, decision, updated_input=None, *, attempt_id,
                                  reject_expired=False):
        with acquire_lock(self._control_lock, blocking=True):
            binding = self._binding(req_id)
            if attempt_id != binding['attempt_id']:
                raise ValueError('Permission attempt mismatch')
            req, res = self._paths(binding)
            request = read_record(req)
            if request is None:
                raise ValueError('Permission request is no longer pending')
            self._validate(request, binding)
            if request['consumed'] or res.exists():
                raise FileExistsError('Permission already answered')
            if reject_expired and request.get('expired'):
                raise ValueError('Permission request expired')
            atomic_write_json(res, dict(binding, decision=decision, updated_input=updated_input))

    def expire_permission(self, req_id):
        """Close an unanswered request. False means an answer was published first."""
        with acquire_lock(self._control_lock, blocking=True):
            binding = self._binding(req_id)
            req, res = self._paths(binding)
            if res.exists():
                return False
            request = _read_json(req)
            self._validate(request, binding)
            atomic_write_json(req, dict(request, expired=True, decision='deny'))
            return True

    def published_response(self, req_id):
        """Read a published answer without recording anything. Raises if there is none."""
        with acquire_lock(self._control_lock, blocking=True):
            binding = self._binding(req_id)
            response = _read_json(self._paths(binding)[1])
            self._validate(response, binding)
            return response

    def consume_permission_response(self, req_id):
        with acquire_lock(self._control_lock, blocking=True):
            binding = self._binding(req_id)
            req, res = self._paths(binding)
            if not res.exists():
                return None
            request = _read_json(req)
            if request['consumed']:
                return None
            self._validate(request, binding)
            response = _read_json(res)
            self._validate(response, binding)
            # Mark first so a crash during cleanup cannot replay an approval.
            atomic_write_json(req, dict(request, consumed=True,
                                        decision=response.get('decision')))
            res.unlink()
            return response
