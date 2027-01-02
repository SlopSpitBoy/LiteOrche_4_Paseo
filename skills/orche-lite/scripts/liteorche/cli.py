"""Command-line interface for the standalone coordinator."""

import argparse
from concurrent.futures import ThreadPoolExecutor
from contextlib import redirect_stderr, redirect_stdout
import datetime
import functools
import hashlib
import json
import locale
import math
import os
from pathlib import Path, PureWindowsPath
import re
import secrets
import shlex
import shutil
import subprocess
import sys
import tempfile
import time

from . import api, detach, hooks, model_scan, orchestration as engine, pi_wake, profiles, runtime as rt, steer, usage
from . import bug_report
from .api import build_ask_prompt, parse_iso_utc
from .wizard_text import CHANGE_LABELS, CHANGED_PI, DONE_PI, SCREENS, manual_prompt, render_briefing, render_screen
from .git_checks import GitError
from .supervisor import cancel_worker, wait_worker
from .watch import (NARROW_COLUMNS, WAITING_EXPIRE_SECONDS, _clean, _fit, _paint, _supervisor_dead,
                    _symbols, _time, _use_color,
                    _width, watch)
from .platform_compat import (ReadDenied, acquire_lock, atomic_write_json, env_value, is_embedded_cli, readable_exists,
                              read_utf8, resolve_safe_executable, run_process_group)


# Include the CLI batch limit in the job serialized for the detached child.
if 'max_usage' not in detach.ARGUMENTS:
    detach.ARGUMENTS += ('max_usage',)


def detect_cli(name):
    try:
        return resolve_safe_executable(name)
    except (OSError, ValueError):
        return None


def create_once(path, text, dry_run):
    if dry_run:
        exists = readable_exists(path) if path.name == profiles.GLOBAL_FILENAME else path.exists()
        action = 'Would keep' if exists or path.is_symlink() else 'Would create'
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


def _print_extra_clis():
    names = [name for name in profiles.EXTRA_CLI_CANDIDATES if detect_cli(name)]
    if names:
        print('Detected extra CLIs (connect as generic):', ', '.join(names))


def _codex_models(home):
    models = []
    try:
        with (home / 'config.toml').open(encoding='utf-8') as config:
            for line in config:
                if line.lstrip().startswith('['):
                    break
                match = re.match(r'\s*model\s*=\s*"([^"\s]+)"', line)
                if match:
                    models.append(match[1])
                    break
    except (OSError, UnicodeError):
        pass
    try:
        cache = json.loads((home / 'models_cache.json').read_text(encoding='utf-8'))
    except (OSError, ValueError):
        return models
    entries = cache.get('models') if isinstance(cache, dict) else None
    if isinstance(entries, list):
        for entry in entries:
            if not isinstance(entry, dict) or entry.get('visibility', 'list') != 'list':
                continue
            slug = entry.get('slug')
            if isinstance(slug, str) and slug and slug.isprintable() and slug not in models:
                models.append(slug)
    return models


LOGIN_COMMANDS = {'claude': ('auth', 'login'), 'codex': ('login',), 'agy': ('login',)}
_STATUS_COMMANDS = {'claude': ('auth', 'status'), 'codex': ('login', 'status'), 'agy': ('login', '--status')}


def _codex_home(home, env):
    directory = home or env_value(env or {}, 'CODEX_HOME') or os.environ.get('CODEX_HOME')
    return Path(directory) if directory else Path.home() / '.codex'


def _codex_default_provider(home):
    """Only the default provider requires a Codex login. Check the top-level selector."""
    try:
        with (home / 'config.toml').open(encoding='utf-8-sig') as config:
            for line in config:
                if line.lstrip().startswith('['):
                    break
                match = re.match(r'''\s*(?:model_provider|"model_provider"|'model_provider')\s*=\s*(.*)''', line)
                if match and not re.fullmatch(r'''(?:"openai"|'openai')\s*(?:#.*)?''', match[1]):
                    return False
                # Older Codex versions can override the provider via a selected profile.
                if re.match(r'''\s*(?:profile|"profile"|'profile')\s*=''', line):
                    return False
    except FileNotFoundError:
        pass
    except (OSError, UnicodeError):
        return False
    return True


def login_status(name, exe, env=None, codex_home=None):
    if profiles.has_auth_env(name, env):
        return 'logged_in'
    if not isinstance(exe, (str, os.PathLike)) or not exe or name not in _STATUS_COMMANDS:
        return 'unknown'
    try:
        # A Windows command wrapper can exit while its child still holds both pipes.
        result = run_process_group([exe, *_STATUS_COMMANDS[name]], cwd=None, timeout=5,
                                   env=None if env is None else {**os.environ, **env})
        code = result.returncode
        if name == 'claude':
            data = json.loads(result.stdout)
            if isinstance(data, dict):
                if code == 0 and data.get('loggedIn') is True:
                    return 'logged_in'
                if code == 1 and data.get('loggedIn') is False:
                    return 'logged_out'
            return 'unknown'
        if code == 0:
            return 'logged_in'
        text = (result.stderr + '\n' + result.stdout).lower()
        if code != 1 or re.search(r'error checking login status|could not verify|verification failed|network error|'
                                  r'timed out|permission denied|operation not permitted|sandbox|unknown command|'
                                  r'unknown option|unrecognized (?:command|option)', text):
            return 'unknown'
        if re.search(r'\bnot logged in\b', text) or (name == 'agy' and re.search(r'\bnot signed in\b', text)):
            if name == 'codex' and not _codex_default_provider(_codex_home(codex_home, env)):
                return 'unknown'
            return 'logged_out'
    except (OSError, subprocess.SubprocessError, ValueError, RuntimeError):
        pass
    return 'unknown'


def cmd_login(args):
    name = args.tool
    ko = (args.lang or _wizard_language()) == 'ko'
    exe = detect_cli(name)
    command = LOGIN_COMMANDS[name]
    if isinstance(exe, (str, os.PathLike)) and exe:
        try:
            result = subprocess.run([exe, *command], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                    stderr=subprocess.DEVNULL, timeout=120)
        except (OSError, subprocess.SubprocessError, ValueError):
            pass
        else:
            status = login_status(name, exe)
            if result.returncode == 0 and status == 'logged_in':
                print(name + (': 로그인됨' if ko else ': logged in'))
                return 0
    program = name
    if is_embedded_cli(name, exe):
        program = subprocess.list2cmdline([str(exe)]) if sys.platform == 'win32' else shlex.quote(str(exe))
    manual = ' '.join((program, *command))
    if ko:
        reason = '로그인 완료를 확인하지 못했습니다.' if exe else '설치 후'
        print(f'{name}: {reason} 터미널에서 직접 실행하세요: {manual}')
    else:
        reason = 'Login not confirmed. Run' if exe else 'Not found. After installing, run'
        print(f'{name}: {reason} in a terminal: {manual}')
    return 1


def install_command(name):
    if sys.platform == 'win32':
        return {'claude': 'irm https://claude.ai/install.ps1 | iex',
                'codex': 'powershell -ExecutionPolicy ByPass -c "irm https://chatgpt.com/codex/install.ps1 | iex"',
                'agy': 'irm https://antigravity.google/cli/install.ps1 | iex'}[name]
    return {'claude': 'curl -fsSL https://claude.ai/install.sh | bash',
            'codex': 'curl -fsSL https://chatgpt.com/codex/install.sh | sh',
            'agy': 'curl -fsSL https://antigravity.google/cli/install.sh | bash'}[name]


class ModelCatalog(dict):
    """Keep list/string catalog compatibility; logged_out also survives JSON round trips."""
    def __init__(self):
        super().__init__()
        self.login_status = {}


def scan_cli_models(codex_home=None, env=None, only=None):
    """Return each detected tool's models or a short failure reason, in detection order."""
    selected = None if only is None else set(only)
    tools = {name: exe for name in (*profiles.AUTH_HINTS, *profiles.EXTRA_CLI_CANDIDATES)
             if (selected is None or name in selected) and (exe := detect_cli(name))}

    def probe(name):
        try:
            exe = tools[name]
            if name == 'vibe':
                exe = detect_cli('vibe-acp')
                if not exe:
                    return 'no listing method (vibe-acp missing)'
            for _ in range(2):
                try:
                    result = model_scan.scan(name, exe, env)
                except Exception:
                    result = 'scan failed'
                if not isinstance(result, str) or result in ('Authentication required', 'no listing method', 'timed out', 'timeout'):
                    break
        except Exception:
            result = 'scan failed'
        if name == 'codex' and isinstance(result, str):
            try:
                return _codex_models(_codex_home(codex_home, env)) or result
            except (OSError, RuntimeError, ValueError):
                pass
        return result

    def scan_tool(name):
        status = login_status(name, tools[name], env, codex_home)
        return status, 'logged_out' if status == 'logged_out' else probe(name)

    catalog = ModelCatalog()
    with ThreadPoolExecutor(max_workers=len(tools) or 1) as pool:
        for name, (status, result) in zip(tools, pool.map(scan_tool, tools)):
            catalog.login_status[name] = status
            catalog[name] = result
    return catalog


def cmd_models(args):
    for name, models in scan_cli_models().items():
        if models == 'logged_out':
            print(f'{name}: login required: orche login {name}')
        else:
            print(f'{name}:', f'unavailable ({models})' if isinstance(models, str) else ', '.join(models))


def _wizard_language():
    """Screen language without --lang: saved setting, then OS display language, then English."""
    return profiles.saved_language() or _system_language()


def _system_language():
    language = ''
    if sys.platform == 'darwin':
        language = _macos_language()
    elif sys.platform == 'win32':
        try:
            import ctypes
            language = locale.windows_locale.get(ctypes.windll.kernel32.GetUserDefaultUILanguage(), '')
        except (AttributeError, OSError):
            pass
    language = language or _locale_language()
    return 'ko' if re.split(r'[-_.@]', language.lower())[0] == 'ko' else 'en'


@functools.lru_cache(maxsize=None)  # Once per process, failures included.
def _macos_language():
    try:
        result = subprocess.run(['/usr/bin/defaults', 'read', '-g', 'AppleLanguages'],
                                stdin=subprocess.DEVNULL, capture_output=True, timeout=1)
    except (OSError, subprocess.SubprocessError):
        return ''
    match = re.match(rb'\s*\(\s*"?([A-Za-z]{2,3})\b', result.stdout)
    return match[1].decode() if match and result.returncode == 0 else ''


def _locale_language():
    """The message language gettext would pick from the environment."""
    current = next((value for name in ('LC_ALL', 'LC_MESSAGES', 'LANG')
                    if (value := os.environ.get(name))), 'C')
    if current.split('.')[0] in ('C', 'POSIX'):
        return ''
    wanted = [item for item in os.environ.get('LANGUAGE', '').split(':') if item]
    if not wanted:
        return current
    return next((item for item in wanted
                 if re.split(r'[_.@]', item)[0] in ('ko', 'en', 'C', 'POSIX')), '')


WRAPPER_MARKER = 'orche-lite orche wrapper'
PATH_LINE = 'export PATH="$HOME/.local/bin:$PATH"'


def _is_windows():
    return os.name == 'nt'


def _helper_path():
    return Path(__file__).resolve().parents[1] / 'orche_helper.py'


def _long_command(*args):
    parts = ['python' if _is_windows() else 'python3', str(_helper_path()), *map(str, args)]
    if _is_windows():
        return subprocess.list2cmdline(parts)
    return ' '.join(shlex.quote(part) for part in parts)


def _resolved(path):
    try:
        return path.resolve()
    except OSError:
        return path.absolute()


def _is_under(path, root):
    try:
        path.relative_to(root)
        return True
    except ValueError:
        return False


def _path_entries(windows):
    sep = ';' if windows else os.pathsep
    entries = []
    for item in os.environ.get('PATH', '').split(sep):
        if not item:
            continue
        expanded = os.path.expanduser(os.path.expandvars(item) if windows else item)
        path = Path(expanded)
        if path.is_absolute():
            entries.append(path)
    return entries


def _shell_config():
    shell = Path(os.environ.get('SHELL', '')).name
    home = Path.home()
    if shell == 'zsh':
        return home / '.zshrc'
    if shell == 'bash':
        return home / ('.bash_profile' if sys.platform == 'darwin' else '.bashrc')
    return home / '.profile'


def _unix_install_target():
    home = _resolved(Path.home())
    local_bin = Path.home() / '.local' / 'bin'
    entries = _path_entries(False)
    if any(_resolved(entry) == _resolved(local_bin) for entry in entries):
        return local_bin, False
    for entry in entries:
        resolved = _resolved(entry)
        if resolved != home and _is_under(resolved, home) and entry.is_dir():
            return entry, False
    return local_bin, True


def _windows_install_target():
    local = os.environ.get('LOCALAPPDATA')
    profile = os.environ.get('USERPROFILE')
    if not local and profile:
        local = str(Path(profile) / 'AppData' / 'Local')
    roots = [_resolved(Path(value)) for value in (local, profile) if value]
    entries = _path_entries(True)
    if local:
        preferred = Path(local) / 'Microsoft' / 'WindowsApps'
        if any(_resolved(entry) == _resolved(preferred) for entry in entries):
            return preferred
    for entry in entries:
        if entry.is_dir() and any(_is_under(_resolved(entry), root) for root in roots):
            return entry
    return None


def _wrapper_text(windows):
    helper = _helper_path()
    if windows:
        # cmd reads a batch file in its active code page, not necessarily UTF-8.
        profile = os.environ.get('USERPROFILE')
        command_path = PureWindowsPath(helper)
        if profile and command_path.is_relative_to(profile):
            command_path = PureWindowsPath('%USERPROFILE%') / command_path.relative_to(profile)
        if not str(command_path).isascii() or '%' in str(command_path).removeprefix('%USERPROFILE%'):
            return None
        return f'@echo off\r\nrem {WRAPPER_MARKER}\r\n"python" "{command_path}" %*\r\n'
    return f'#!/bin/sh\n# {WRAPPER_MARKER}\nexec python3 {shlex.quote(str(helper))} "$@"\n'


def _write_wrapper(path, windows):
    if path.exists() or path.is_symlink():
        try:
            return WRAPPER_MARKER in path.read_text(encoding='utf-8', errors='replace')
        except OSError:
            return False
    text = _wrapper_text(windows)
    if text is None:
        return False
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open('x', encoding='utf-8', newline='') as stream:
        stream.write(text)
    if not windows:
        os.chmod(path, 0o755)
    return True


def _add_path_line(config):
    try:
        text = config.read_text(encoding='utf-8')
    except FileNotFoundError:
        text = ''
    if PATH_LINE in text.splitlines():
        return
    if text and not text.endswith('\n'):
        text += '\n'
    config.parent.mkdir(parents=True, exist_ok=True)
    config.write_text(text + PATH_LINE + '\n', encoding='utf-8')


def ensure_orche_command():
    """Create a small `orche` launcher when none exists. Returns True if usable."""
    try:
        existing = detect_cli('orche')
    except (OSError, ValueError):
        existing = None
    if existing:
        return True  # Our wrapper or another orche: never overwrite it.
    windows = _is_windows()
    try:
        if windows:
            target_dir = _windows_install_target()
            if target_dir is None:
                return False
            return _write_wrapper(target_dir / 'orche.cmd', True)
        target_dir, add_line = _unix_install_target()
        target_dir.mkdir(parents=True, exist_ok=True)
        if not _write_wrapper(target_dir / 'orche', False):
            return False
        if add_line:
            _add_path_line(_shell_config())
        return True
    except OSError:
        return False


def _orche_command_available():
    try:
        if detect_cli('orche'):
            return True
    except (OSError, ValueError):
        pass
    if _is_windows():
        return False
    target = Path.home() / '.local' / 'bin' / 'orche'
    try:
        if not target.is_file() or WRAPPER_MARKER not in target.read_text(
                encoding='utf-8', errors='replace'):
            return False
    except OSError:
        return False
    if any(_resolved(entry) == _resolved(target.parent) for entry in _path_entries(False)):
        return True
    try:
        return PATH_LINE in _shell_config().read_text(encoding='utf-8').splitlines()
    except OSError:
        return False


def _emit_screen(text, output):
    if output is not None:
        output.write_bytes(text.encode('utf-8'))
    elif hasattr(sys.stdout, 'buffer'):
        sys.stdout.flush()
        sys.stdout.buffer.write(text.encode('utf-8'))
    else:
        sys.stdout.write(text)


def _changed_screen(lang, items, pi_installed):
    template = SCREENS['changed'][0 if lang == 'ko' else 1]
    changes = '\n'.join('- ' + item for item in items)
    pi = CHANGED_PI[lang] if pi_installed else ''
    return template.format(changes=changes, pi=pi)


def _parse_role_spec(text):
    if '=' not in text:
        raise ValueError('Expected ROLE=PROVIDER:MODEL[,PROVIDER:MODEL...]')
    role, rest = text.split('=', 1)
    role = role.strip()
    if role not in profiles.ROLE_NAMES:
        raise ValueError('Unknown role: ' + role + '. Use: ' + ', '.join(profiles.ROLE_NAMES))
    candidates = []
    for spec in (part.strip() for part in rest.split(',')):
        if not spec:
            continue
        thinking = None
        if spec.rpartition('@')[2].lower() in model_scan.REASONING_LEVELS and '@' in spec:
            spec, thinking = spec.rsplit('@', 1)
            thinking = thinking.strip()
        if ':' not in spec:
            raise ValueError('Expected PROVIDER:MODEL, got: ' + spec)
        provider, model = (part.strip() for part in spec.split(':', 1))
        if not provider or not model:
            raise ValueError('Expected PROVIDER:MODEL, got: ' + spec)
        candidate = {'provider': provider, 'model': model}
        if thinking:
            candidate['thinking'] = thinking
        candidates.append(candidate)
    if not candidates:
        raise ValueError('No models given for role ' + role)
    return role, candidates


def cmd_set(args):
    lang = args.lang or _wizard_language()
    settings = {}
    if args.parallel is not None:
        settings['parallel'] = args.parallel
    if args.briefing is not None:
        settings['briefing'] = args.briefing
    if args.usage_display is not None:
        settings['usage_display'] = args.usage_display
    for key in profiles.REPEAT_MODES:
        value = getattr(args, key)
        if value is not None:
            settings[key] = value
    roles = {}
    for item in args.role or []:
        role, candidates = _parse_role_spec(item)
        roles[role] = candidates
    if not (settings or roles or args.permissions):
        raise ValueError('No changes given')
    installed = save_choices({**settings, 'language': args.lang} if args.lang else settings,
                             roles, args.permissions, args.pi_wake)
    text = change_result(lang, settings, roles, args.permissions, installed)
    _emit_screen(text, args.output)


def save_choices(settings, roles, permissions, wake, initial_profiles=None):
    config = profiles.default_home() / profiles.GLOBAL_FILENAME
    installed = False
    if wake == 'install':
        before = pi_wake.status()
        pi_wake.manage('install', False)
        installed = before != 'installed'
    try:
        profiles.save_changes(config, settings=settings or None, roles=roles or None,
                              permissions=permissions, initial_profiles=initial_profiles, wake=wake)
    except (OSError, ValueError, profiles.ProfileError):
        if installed and before == 'missing' and pi_wake.status() == 'installed':
            pi_wake.manage('remove', False)
        raise
    return installed


def change_result(lang, settings, roles, permissions, pi_installed):
    labels = CHANGE_LABELS[lang]
    items = []
    if permissions:
        items.append(f"{labels['permissions']}: `{permissions}`")
    if 'parallel' in settings:
        items.append(f"{labels['parallel']}: `{settings['parallel']}`")
    if 'finish' in settings:
        items.append(f"{labels['finish']}: `{settings['finish']}`")
    if 'briefing' in settings:
        items.append(f"{labels['briefing']}: `{settings['briefing']}`")
    if 'usage_display' in settings:
        label = '사용량 표시' if lang == 'ko' else 'Usage display'
        items.append(f"{label}: `{settings['usage_display']}`")
    if 'fix_cycles' in settings or 'debate_rounds' in settings:
        parts = [f"`{key}: {settings[key]}`"
                 for key in ('fix_cycles', 'debate_rounds') if key in settings]
        items.append(f"{labels['repeat']}: " + ', '.join(parts))
    for role in profiles.ROLE_NAMES:
        if role in roles:
            picks = ', '.join(f"`{c['provider']}: {c['model']}`" for c in roles[role])
            items.append(f"{labels[role]}: {picks}")
    return _changed_screen(lang, items, pi_installed) + '\n'


_TIERS = {'4-1': model_scan.TOP, '4-2': model_scan.MID, '4-3': model_scan.TOP,
          '4-4': model_scan.MID, '4-5': model_scan.TOP, '4-6': model_scan.LOW}


def _wizard_catalog(path):
    if path is None:
        return scan_cli_models()
    if path.exists():
        data = json.loads(path.read_text(encoding='utf-8'))
        if not isinstance(data, dict) or not all(isinstance(v, (list, str)) for v in data.values()):
            raise ValueError('Invalid model catalog')
        return data
    data = scan_cli_models()
    atomic_write_json(path, data)
    return data


def _scan_failures(catalog, ko, interactive):
    rows = []
    for name, models in catalog.items():
        if not isinstance(models, str):
            continue
        if models == 'logged_out':
            reason = ('로그인이 필요합니다: ' if ko else 'Login required: ') + f'`orche login {name}`'
        elif models == 'Authentication required':
            reason = ('로그인 정보를 확인하지 못했습니다. 로그인했다면 현재 앱의 샌드박스가 접근을 막았을 수 있습니다.' if ko else
                      "Couldn't verify sign-in. If you're signed in, this app's sandbox may be blocking access.")
        elif models in ('timed out', 'timeout'):
            reason = '응답 시간이 초과되었습니다.' if ko else 'Timed out.'
        else:
            reason = '모델 목록을 읽지 못했습니다.' if ko else "Couldn't read the model list."
        rows.append(f'- {name}: {reason}')
    if not rows:
        return ''
    title = '**모델을 불러오지 못한 도구**' if ko else "**Tools whose models couldn't be loaded**"
    if interactive:
        rows.append('해결한 뒤 "다시 확인"이라고 답하면 이 도구들만 다시 확인합니다.' if ko else
                    'After fixing the issue, reply "retry" to check only these tools again.')
    return '\n' + '\n'.join([title, *rows]) + '\n'


def model_screen(args, lang, text, catalog, interactive=False):
    """Return the exact screen and the numbered values used to build it."""
    review = args.step in ('4-4', '4-5')
    groups = model_scan.wizard_groups(catalog, review)
    ko = lang == 'ko'
    if not groups:
        failures = _scan_failures(catalog, ko, interactive)
        if failures:
            title = '사용 가능한 모델을 찾지 못했습니다.' if ko else 'No available models were found.'
            return title + '\n\n1. ' + manual_prompt(lang) + '\n' + failures, []
        if (review and model_scan.wizard_groups(catalog, False)) or getattr(args, 'manual_only', False):
            return text.format(models='', n=1), []
        raise ValueError('사용 가능한 모델을 찾지 못했습니다.' if ko else 'No usable scanned models.')
    if args.all_tools:
        title = '도구를 골라 주세요.' if ko else 'Choose a tool.'
        rows = [f'{i}. `{group}`' for i, group in enumerate(groups, 1)]
        rows.append(f'{len(rows)+1}. **' + ('직접 입력**' if ko else 'Enter manually**'))
        return title + '\n\n' + '\n'.join(rows) + '\n' + _scan_failures(catalog, ko, interactive), list(groups)
    if args.tool is not None and args.tool not in groups:
        raise ValueError('Unknown tool: ' + args.tool)
    tier = _TIERS[args.step]
    eligible = model_scan.shortlist(groups, tier)
    choices = groups[args.tool] if args.tool else eligible
    preferred = []
    for value in args.model or []:
        base = model_scan.strip_reasoning_level(value.strip())
        if base not in choices:
            raise ValueError('Unknown --model TOOL:MODEL. Usable scanned values: ' + ', '.join(choices))
        preferred.append(base)
    workers = args.worker or []
    if workers and (not review or any(':' not in value for value in workers)):
        raise ValueError('--worker TOOL:MODEL is only valid for review roles')
    lines = [f"{number}. `{value.replace(':', ': ', 1)}`" for number, value in enumerate(choices, 1)]
    if not args.tool:
        lines.append(f'{len(lines)+1}. **' + ('전체 보기**' if ko else 'View all**'))
    return text.format(models='\n'.join(lines), n=len(choices) + (1 if args.tool else 2)), choices


def _briefings(path):
    try:
        records = json.loads(read_utf8(path))
    except FileNotFoundError:
        return {}
    if not isinstance(records, dict):
        raise ValueError('Invalid briefings.json')
    now = time.time()
    return {key: row for key, row in records.items() if isinstance(row, dict)
            and type(row.get('created_at')) in (float, int)
            and now - 7 * 86400 <= row['created_at'] <= now}


def _record_briefing(key, screen, mode):
    if not key.strip() or key == 'skip' or len(key) > 128:
        raise ValueError('Use a nonempty briefing ID of at most 128 characters other than skip')
    path = profiles.default_home() / 'briefings.json'
    with acquire_lock(path.with_suffix('.lock'), blocking=True):
        records = _briefings(path)
        records[key] = dict(cwd=os.path.normcase(os.getcwd()), mode=mode, created_at=time.time(),
                            digest=hashlib.sha256(screen.encode('utf-8')).hexdigest())
        recent = sorted(records, key=lambda k: records[k]['created_at'])[-256:]
        atomic_write_json(path, {k: records[k] for k in recent})


def cmd_wizard(args):
    lang = args.lang or _wizard_language()
    if args.step not in _TIERS:
        if args.model:
            raise ValueError('--model is only valid for steps 4-1 through 4-6')
        if args.worker or args.catalog or args.tool or args.all_tools:
            raise ValueError('Model options are only valid for steps 4-1 through 4-6')
    if args.step == 'briefing':
        if args.input is None:
            raise ValueError('--input is required for step briefing')
        if args.item or args.pi_installed or args.single:
            raise ValueError('--item, --pi-installed and --single are not valid for step briefing')
        try:
            data = json.loads(args.input.read_text(encoding='utf-8'))
        except (OSError, ValueError) as exc:
            raise ValueError('briefing input must be a readable UTF-8 JSON file: ' + str(exc))
        mode = args.mode or profiles.load_setting('briefing')
        screen = render_briefing(data, lang, mode) + '\n'
        if args.brief_id is not None:
            _record_briefing(args.brief_id, screen, mode)
        _emit_screen(screen, args.output)
        return
    if args.mode or args.brief_id is not None:
        raise ValueError('--mode and --brief-id are only valid for step briefing')
    if args.input is not None:
        raise ValueError('--input is only valid for step briefing')
    single_steps = ('1', '1-2', '2', '3', *_TIERS, '4-7', '5/6')
    if args.single and args.step not in single_steps:
        raise ValueError('--single is only valid for steps ' + ', '.join(single_steps))
    if args.pi_installed and args.step not in ('done', 'help', 'changed'):
        raise ValueError('--pi-installed is only valid for steps done, help and changed')
    text = fixed_screen(args.step, lang, args.single, args.pi_installed)
    if args.step in _TIERS:
        text, _ = model_screen(args, lang, text, _wizard_catalog(args.catalog))
    if args.step == 'changed':
        if not args.item:
            raise ValueError('--item is required for step changed')
        text = _changed_screen(lang, args.item, args.pi_installed) + '\n'
    elif args.item:
        raise ValueError('--item is only valid for step changed')
    _emit_screen(text, args.output)


def fixed_screen(step, lang, single=False, installed=False):
    text = render_screen(step, lang, single) + '\n'
    if step in ('done', 'help'):
        if not _orche_command_available():
            for sub in ('watch', 'usage', 'doctor'):
                text = text.replace('orche ' + sub, _long_command(sub))
        if installed:
            text = text.rstrip('\n') + DONE_PI[lang] + '\n'
    return text


def _repeat_count(mode):
    def parse(value):
        if value == mode:
            return value
        if value.isdecimal() and int(value) >= 1:
            return int(value)
        raise argparse.ArgumentTypeError(f'expected a positive integer or {mode}')
    return parse


def cmd_init(args):
    _print_extra_clis()
    roster = {name: {'provider': name} for name in profiles.AUTH_HINTS if detect_cli(name)}
    updates = {key: getattr(args, key) for key in (*profiles.REPEAT_MODES, 'parallel', 'briefing')
               if getattr(args, key, None) is not None}
    config = profiles.default_home() / profiles.GLOBAL_FILENAME
    readable_exists(config)
    if args.add_cli or args.skip_cli or args.pi_wake:
        if args.add_cli and args.add_cli not in roster:
            raise ValueError(f'{args.add_cli} not detected on PATH')
        if args.pi_wake in ('install', 'remove'):
            if 'pi' not in roster and os.environ.get('PI_CODING_AGENT') != 'true':
                raise ValueError('Pi not detected. Make sure pi is on PATH and try again.')
            print(pi_wake.manage(args.pi_wake, args.dry_run))
        if args.pi_wake != 'remove' and profiles.update_setup(
                config, add=args.add_cli, skip=args.skip_cli, wake=args.pi_wake, dry_run=args.dry_run):
            if args.add_cli:
                print('Would add' if args.dry_run else 'Added', 'profile:', args.add_cli)
            elif args.pi_wake == 'install':
                print('Would clear' if args.dry_run else 'Cleared', 'Pi wake skip')
            else:
                print('Would skip' if args.dry_run else 'Skipped', 'hint:', args.skip_cli or 'Pi wake')
        if not (updates or args.permissions or args.workflow):
            return
    print('Detected:', ', '.join(roster) or 'none')
    if (not args.pi_wake and ('pi' in roster or os.environ.get('PI_CODING_AGENT') == 'true')
            and not profiles.hint_skips()[0] and pi_wake.status() == 'missing'):
        print('Optional: wake on Pi steering messages with',
              detach.command_line('init', '--pi-wake', 'install'))
    print('Proposed profiles (CLI defaults):')
    print(profiles.format_profiles_table(roster))
    print('omp is not a built-in provider; install pi for the pi profile.')
    if not roster:
        print('No supported CLI found. Install one on PATH, then run init if the file is absent')
        print('or add a profile manually if it already exists.')
    create_once(config, json.dumps({'profiles': roster}, indent=2) + '\n', args.dry_run)
    if updates:
        if not args.dry_run:
            profiles.save_settings(config, updates)
        print('Would set' if args.dry_run else 'Set', json.dumps(updates))
    init_permissions(config, args)
    if args.workflow:
        prepare_workflow(args.dry_run)
    if not args.dry_run:
        ensure_orche_command()


def prepare_workflow(dry_run=False):
    for filename, title, purpose in [
        ('PLAN.md', 'Plan', 'The approved spec and steps for the current task.'),
        ('BOARD.md', 'Progress', 'Live status and next step only. Keep this file to at most 20 lines.'),
        ('NOTES.md', 'Notes', 'Investigation for the current step only. Do not list to-dos.'),
        ('BACKLOG.md', 'Backlog', 'Follow-up work only.'),
        ('DEAD_ENDS.md', 'Dead Ends', 'Permanent do-not-retry constraints only.'),
    ]:
        create_once(Path('workflow') / filename, f'# {title}\n<!-- {purpose} -->\n', dry_run)
    create_once(Path('workflow/history'), None, dry_run)


NO_PERMISSION_SWITCH = ('pi and generic providers have no permission switch; '
                        'this choice does not change them. For both ask and auto, '
                        'agy defaults to auto (commands run without approval); '
                        'codex uses the workspace sandbox.')


def ask_permissions():
    """Prompt until the user picks; end of input leaves the choice unset."""
    print('Worker permissions for implementation steps:')
    print('  1 ask    - stop for each risky command')
    print('  2 auto   - routine work proceeds, risky actions are blocked or asked')
    print('  3 bypass - recommended; avoids sandbox blocks; destructive commands run without confirmation')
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
            if not stored and readable_exists(config):
                profiles.check_permissions_writable(json.loads(read_utf8(config)))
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


def cmd_hooks(args):
    if args.action in ('install', 'remove') and not args.harness:
        raise ValueError('--harness is required for install and remove')
    names = hooks.HARNESSES if args.harness in (None, 'all') else (args.harness,)
    config = profiles.default_home() / profiles.GLOBAL_FILENAME
    if args.action == 'status':
        result = {name: hooks.status(name) for name in names}
    elif args.action == 'skip':
        profiles.set_guard_hooks_skip(config, True, args.dry_run)
        result = {'hints': 'Would skip guard hook hints' if args.dry_run else 'Guard hook hints skipped'}
    else:
        if len(names) > 1 and not args.dry_run:
            # Reject modified configurations before changing any harness.
            for name in names:
                hooks.manage(name, args.action, dry_run=True)
        result = {name: hooks.manage(name, args.action, args.dry_run) for name in names}
        if args.action == 'install':
            profiles.set_guard_hooks_skip(config, False, args.dry_run)
    if args.json:
        return 0, result, None
    for name, value in result.items():
        line = f'{name}: {value}' if args.action == 'status' else value
        _emit_screen(line + '\n', None)
    if args.action == 'status' and result.get('codex') in ('installed', 'outdated'):
        print('Codex requires one-time approval in a terminal: `codex` -> `/hooks`. '
              'The ChatGPT desktop app chat cannot open `/hooks`.')


def cmd_doctor(args):
    _print_extra_clis()
    print('CLI / login status and local hints:')
    tools = {name: detect_cli(name) for name in profiles.AUTH_HINTS}
    with ThreadPoolExecutor(max_workers=len(tools)) as pool:
        statuses = dict(zip(tools, pool.map(login_status, tools, tools.values())))
    detected = []
    for name, executable in tools.items():
        status = statuses[name]
        if executable and status != 'logged_out':
            detected.append(name)
        hint = f'orche login {name}' if status == 'logged_out' else profiles.auth_hint(name)
        source = ' (app embedded)' if is_embedded_cli(name, executable) else ''
        print(f"  {name}: {'installed' if executable else 'not found'}{source}; login: {status}; auth: {hint}")
    if 'pi' in detected:
        print('Pi wake extension:', pi_wake.status())
    print('Guard hooks:', ', '.join(f'{name}: {state}' for name, state in hooks.all_status().items()))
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
    roster = profiles.load_profiles(project_dir=Path.cwd())
    print(profiles.format_profiles_table(roster))
    permissions = profiles.load_permissions()
    if permissions:
        print('Permissions:', permissions)
    print('Finish:', profiles.load_setting('finish'))
    print('Fix cycles:', profiles.load_setting('fix_cycles'))
    print('Debate rounds:', profiles.load_setting('debate_rounds'))
    print('Parallel:', profiles.load_setting('parallel'))
    print('Briefing:', profiles.load_setting('briefing'))
    if os.environ.get('LITEORCHE_WORKER'):
        return
    config = profiles.default_home() / profiles.GLOBAL_FILENAME
    from .setup_wizard import PENDING
    if readable_exists(config.parent / PENDING):
        print('Setup pending. Resume with `orche setup`.')
        return
    if not readable_exists(config):
        print('Setup missing. Run `orche setup`.')
        return
    if not permissions:
        print('Permissions unset. Run `orche setup` to choose them.')
        return
    roles = profiles.load_roles()
    for role in profiles.ROLE_NAMES:
        if roles.get(role):
            print('Candidates ' + role + ':', ', '.join(
                f"{c['provider']}/{c['model']}" for c in roles[role]))
    skip_wake, skipped = profiles.hint_skips()
    entries = [roster[key] for key in roster if profiles.valid_profile(key, roster[key])]
    in_pi = os.environ.get('PI_CODING_AGENT') == 'true'
    if not skip_wake and (in_pi or (any(e['provider'] == 'pi' for e in entries) and detect_cli('pi'))):
        state = pi_wake.status()
        if state == 'missing':
            print('HINT: Pi wake missing: ask with orche setup 4-7.')
        elif state == 'outdated':
            print('HINT: Pi wake outdated: update without asking:',
                  detach.command_line('init', '--pi-wake', 'install'), 'then /reload')
    if not profiles.guard_hooks_skipped() and hooks.eligible_harnesses(detect_cli):
        print('HINT: Guard hooks: ask with orche setup 4-8')


def cmd_usage(args):
    usage_display = args.usage_display or profiles.load_setting('usage_display')
    summary = usage.summarize_usage(rt.runtime_root(), args.since_hours)
    probes = usage.load_and_run_usage_probes()
    if not sys.stdout.isatty():
        print(format_usage(summary, probes, usage_display=usage_display))
        return
    if hasattr(sys.stdout, 'reconfigure'):
        sys.stdout.reconfigure(errors='replace')
    columns = shutil.get_terminal_size((100, 24)).columns or 100
    lines = usage_screen(summary, _with_codex_resets(probes), max(21, columns),
                         args.lang or _wizard_language(), since_hours=args.since_hours, usage_display=usage_display,
                         color=_use_color(sys.stdout))
    symbols = _symbols(sys.stdout)
    print('\n'.join(line.translate(symbols) for line in lines))


def _with_codex_resets(probes):
    """For the screen only: show a Codex limit whose reset time has passed as full."""
    return usage.with_codex_local_resets(probes)


def _usage_accounts(probes, lang=None):
    accounts = {}
    for probe in probes:
        provider = probe.get('provider') or probe.get('name')
        key = probe.get('account') or None
        accounts.setdefault(provider, {}).setdefault(key, []).append(probe)
    titles = {}
    if lang is not None:
        for provider, groups in accounts.items():
            by_title = {}
            for index, (key, rows) in enumerate(groups.items(), 1):
                title = next((r['account_label'] for r in rows if r.get('account_label')), None)
                if not title and len(groups) > 1:
                    fallback = ('계정 ' if lang == 'ko' else 'Account ') + str(index)
                    title = next((r['account_email'] for r in rows if r.get('account_email')), fallback)
                if title:
                    by_title.setdefault(_clean(title), []).append(key)
            for title, keys in by_title.items():
                for index, key in enumerate(keys, 1):
                    titles[provider, key] = title if len(keys) == 1 else f'{title} ({index})'
    for probe in probes:
        provider = probe.get('provider') or probe.get('name')
        key = probe.get('account') or None
        if lang is None:
            display = probe.get('account_label') or ((key or 'default') if len(accounts[provider]) > 1 else None)
        else:
            display = titles.get((provider, key))
        yield probe, display


_USAGE_WORDS = {
    'ko': {'5h': '5시간', 'weekly': '주간', 'monthly': '월간', 'current': '현재',
           'reset': '%s 초기화', 'days': '월화수목금토일', 'failed': '확인 못 함',
           'unknown': '남은 양 알 수 없음', 'none': '한도 정보 없음',
           'remaining': '남음', 'used': '사용', 'balance': '잔액', 'credits': '크레딧',
           'history': '누적 기록', 'recent': '최근 %g시간 기록', 'empty': '없음',
           'runs': '실행 %s', 'in': '입력 %s', 'out': '출력 %s', 'cached': '캐시 %s',
           'cache_write': '캐시 저장 %s',
           'errors': {'timeout': '시간 초과', 'invalid credentials': '로그인 정보 오류',
                      'invalid response': '응답 오류', 'request failed': '요청 실패',
                      'keychain unavailable': '키체인을 열 수 없음',
                      'response too large': '응답이 너무 큼'}},
    'en': {'5h': '5h', 'weekly': 'weekly', 'monthly': 'monthly', 'current': 'current',
           'reset': 'resets %s', 'days': ('Mon', 'Tue', 'Wed', 'Thu', 'Fri', 'Sat', 'Sun'),
           'failed': 'Could not check', 'unknown': 'Amount left unknown', 'none': 'No quota data',
           'remaining': 'left', 'used': 'used', 'balance': 'Balance', 'credits': 'credits',
           'history': 'History', 'recent': 'Last %gh', 'empty': 'none',
           'runs': 'runs %s', 'in': 'in %s', 'out': 'out %s', 'cached': 'cached %s',
           'cache_write': 'cache write %s', 'errors': {}},
}


def _reset_text(value, words, narrow):
    reset = usage._parse_ts(value)
    try:
        now = datetime.datetime.now(datetime.timezone.utc)
        local = reset.astimezone()
        text = local.strftime('%H:%M')
        if local.date() != now.astimezone().date():
            day = ('%d/%d' % (local.month, local.day) if reset - now >= datetime.timedelta(days=7)
                   else words['days'][local.weekday()])
            text = day + ' ' + text
    except (AttributeError, OverflowError, OSError, ValueError):
        text = _clean(value)[:40]
    return text if narrow else words['reset'] % text


def _short_count(value):
    for size, unit in ((10 ** 9, 'B'), (10 ** 6, 'M'), (10 ** 3, 'k')):
        if value >= size:
            return '%.1f%s' % (value / size, unit)
    return str(value)


def _usage_number(value, grouped=False):
    return format(value, ',.2f' if grouped else '.2f').rstrip('0').rstrip('.')


def _balance_text(probe):
    amount = probe['balance']
    currency = _clean(probe.get('currency') or '')
    symbol = {'USD': '$', 'CNY': '¥', 'KRW': '₩'}.get(currency.upper())
    if symbol:
        return f'{symbol}{amount:.2f}'
    unit = currency or _clean(probe.get('unit') or '')
    return (_usage_number(amount) + ' ' + unit).rstrip()


def _credit_text(probe, usage_display, words=None):
    left, total = probe.get('credits_remaining'), probe.get('credits_total')
    if left is None or total is None:
        return ''
    left = max(0, min(total, left))
    amount = total - left if usage_display == 'used' else left
    if words is None:
        return f'credits={_usage_number(amount)}/{_usage_number(total)}'
    unit = _clean(probe.get('credits_unit') or 'credits')
    if unit == 'credits':
        unit = words['credits']
    return f'{_usage_number(amount, True)} / {_usage_number(total, True)} {unit}'


def usage_screen(summary, probes, columns, lang, *, since_hours=None, color=False, usage_display='remaining'):
    """Quota bars and one ledger line for a terminal; pipes keep ``format_usage``."""
    words = _USAGE_WORDS[lang]
    width, narrow = columns - 1, columns < NARROW_COLUMNS
    cells = min(10 if narrow else 20, max(1, width - 13))
    groups = {}
    for probe, display in _usage_accounts(probes, lang):
        provider = _clean(probe.get('provider') or probe.get('name') or '?')
        window = _clean(probe.get('label') or '')
        title = {'codex': 'Codex', 'claude': 'Claude', 'codebuddy': 'CodeBuddy',
                 'deepseek': 'DeepSeek'}.get(provider, provider)
        if provider == 'agy':
            title = 'Antigravity'
            for prefix, name in (('gemini', 'Gemini'),
                                 ('3p', 'Claude·GPT' if lang == 'ko' else 'Claude & GPT')):
                if window.lower().startswith(prefix + '-'):
                    title, window = 'Antigravity · ' + name, window[len(prefix) + 1:]
                    break
        if display:
            title += ' · ' + _clean(display)
        weekly = window == 'weekly'
        if window in ('5h', 'weekly', 'monthly', 'current'):
            window = words[window]
        left, tone, meter = probe.get('remaining_percent'), None, ''
        credits = ''
        label = ''
        if probe.get('status') != 'ok':
            # A probe's stderr may hold anything, so only its exit code is shown.
            reason = _clean(str(probe.get('error')).split(':')[0])[:80]
            parts = [words['failed'], words['errors'].get(reason, reason), window]
        elif left is None and probe.get('balance') is not None:
            parts = [words['balance'] + ' ' + _balance_text(probe)]
        elif type(left) not in (int, float) or not math.isfinite(left):
            parts = [words['unknown'], window]
        else:
            left = max(0, min(100, left))
            left_int = max(0, min(100, int(left + 0.5)))
            shown_int = 100 - left_int if usage_display == 'used' else left_int
            credits = _credit_text(probe, usage_display, words)
            tone = 'red' if left <= 10 else 'yellow' if left <= 50 else 'green'
            reset = probe.get('reset_at')
            parts = [window, _reset_text(reset, words, narrow) if reset and left < 100 else '']
            label = '  %3d%% %s' % (shown_int, words[usage_display])
        detail = ' · '.join(part for part in parts if part)
        if label:
            room = width - 4 - _width(label) - _width(detail)
            size = room if detail and 5 <= room < cells else cells
            filled = int(shown_int * size / 100 + 0.5)
            meter = '█' * filled + '░' * (size - filled) + label
        body = (meter + '  ' + detail).rstrip() if meter else detail
        if credits and _width(body + '  ' + credits) + 2 <= width:
            body, credits = body + '  ' + credits, ''
        groups.setdefault((title, probe.get('account') or None), []).append(
            (weekly, body, meter, tone, credits))

    lines = []
    for (title, _account), rows in groups.items():
        lines.extend(([''] if lines else []) + [_fit(title, width)])
        rows.sort(key=lambda row: row[0])  # stable: only weekly moves down
        for index, (_, body, meter, tone, credits) in enumerate(rows):
            line = _fit(('└ ' if index + 1 == len(rows) else '├ ') + body, width).rstrip()
            if color and tone:
                line = line.replace(meter, _paint(meter, tone), 1)
            lines.append(line)
            if credits:
                lines.append(_fit('  ' + credits, width))
    if not lines:
        lines.append(_fit(words['none'], width))

    total = summary.get('total') or {}
    parts = [words[key] % _short_count(total[field]) for key, field in (
        ('runs', 'runs'), ('in', 'input_tokens'), ('out', 'output_tokens'),
        ('cached', 'cached_tokens'), ('cache_write', 'cache_creation_tokens'))
        if total.get(field) is not None]
    if total.get('cost_usd') is not None:
        parts.append('$%.2f' % total['cost_usd'])
    title = words['history'] if since_hours is None else words['recent'] % since_hours
    parts = parts if total.get('runs') else [words['empty']]
    history = title + ':'
    lines.append('')
    for index, part in enumerate(parts):
        joined = history + (' · ' if index else ' ') + part
        if _width(joined) > width:  # wrap, never cut a total
            lines.append(_fit(history, width))
            history = '  ' + part
        else:
            history = joined
    lines.append(_fit(history, width))
    return lines


def format_usage(summary, probes, *, usage_display='remaining'):
    def short(value, limit=60):
        return engine._one_line(str(value))[:limit]

    lines = []
    for probe, display in _usage_accounts(probes):
        line = ' '.join(short(value) for value in
                        (probe.get('name'), probe.get('provider'), probe.get('label')) if value)
        if probe.get('status') == 'ok':
            left = probe.get('remaining_percent')
            if left is None and probe.get('balance') is not None:
                line += ' balance=' + _balance_text(probe)
            elif left is None:
                line += ' ' + usage_display + '=unknown'
            else:
                shown = 100 - left if usage_display == 'used' else left
                line += f" {_usage_number(shown)}% {_USAGE_WORDS['en'][usage_display]}"
                credits = _credit_text(probe, usage_display)
                if credits:
                    line += ' ' + credits
            if probe.get('reset_at'):
                line += ' reset=' + short(probe['reset_at'])
        else:
            # A probe's stderr may hold anything, so only its exit code is shown.
            line += ' ERROR: ' + short(str(probe.get('error')).split(':')[0], 80)
        if display:
            line += ' account=' + short(display)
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
    target = getattr(args, 'worker', None) or args.state
    options = {}
    if getattr(args, 'run_id', None) is not None:
        options['run_id'] = args.run_id
    if getattr(args, 'replace', False):
        options['replace'] = True
    try:
        if options:
            return steer.request_steer(target, message, args.step, **options)
        return steer.request_steer(target, message, args.step)
    except steer.Refused as exc:
        raise api.LiteOrcheError(str(exc), code='steer_refused') from exc


def cmd_steer(args):
    result = steer_worker(args)
    items = result.get('deliveries') or [result]
    pending = []
    for item in items:
        if item['delivery'] == 'delivered':
            print(f"DELIVERED {item['step_id']}: the worker session was resumed with the instruction.")
        else:
            print(f"QUEUED {item['step_id']}: not delivered yet; the run output reports the outcome.")
            pending.append(item['request_id'])
        print('REQUEST:', item['request_id'])
    # A resolved request would make every repeated wait return at once.
    state = getattr(args, 'state', None)
    if state is not None and Path(state).exists() and not getattr(args, 'worker', None):
        print('CHECK:', detach.status_command(Path(state).resolve(),
                                             pending[0] if pending else None))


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
                   timeout=args.timeout, waiter=wait_worker, redact_output=redact_output,
                   max_usage=getattr(args, 'max_usage', None))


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
                      rounds=args.rounds, max_usage=getattr(args, 'max_usage', None),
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
                       step_ids=args.step, _require_preview=True)
    if isinstance(result, dict) and result.get('ok') is False:
        return 1, result, error_info('failed', result.get('error') or 'merge failed')
    return 0, result, None


def json_clean(args):
    result = api.clean(args.state, approve=args.approve, force=args.force,
                       step_ids=args.step, _require_preview=True)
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
        if args.cmd == 'steer':
            if args.state is None and args.worker is None:
                parser.error('state or --worker is required')
            if args.state is not None and args.worker is not None:
                parser.error('state and --worker cannot be used together',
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


def _pre_dispatch(args):
    if args.cmd not in (*detach.COMMANDS, 'ask', 'debate', 'launch'):
        return
    if os.environ.get('LITEORCHE_WORKER') or getattr(args, 'dry_run', False):
        return
    if args.cmd in detach.COMMANDS and args.state and args.state.is_file():
        return
    from .setup_wizard import PENDING
    home = profiles.default_home()
    if readable_exists(home / PENDING):
        raise ValueError('Setup pending. NEXT: Resume with `orche setup`.')
    mode = profiles.saved_briefing()
    if mode not in ('show', 'confirm') or args.brief_id == 'skip':
        return
    wait = ' and wait for user approval' if mode == 'confirm' else ''
    if args.brief_id:
        path = home / 'briefings.json'
        with acquire_lock(path.with_suffix('.lock'), blocking=True):
            records = _briefings(path)
            row = records.get(args.brief_id, {})
            if (row.get('cwd') == os.path.normcase(os.getcwd()) and row.get('digest')
                    and row.get('mode') in (mode, 'confirm')):
                if args.cmd not in detach.COMMANDS:
                    return
                if row.get('used') and not args.planned:
                    if row['mode'] == 'confirm':
                        wait = ' and wait for user approval'
                    raise ValueError(
                        'Briefing already used. NEXT: Render a short follow-up briefing with a fresh ID '
                        '(`orche wizard briefing --brief-id <NEW_ID> --input FILE`, "followup": true), '
                        f'show stdout verbatim{wait}, then run with `--brief-id <NEW_ID>`. '
                        'Use --planned only if this work was listed in the approved briefing.')
                # Reserve before launching, without holding the lock while workers run.
                previous = row.get('used')
                row['used'] = secrets.token_hex(12)
                atomic_write_json(path, records)
                if not previous:
                    return path, row['used']
                return
    raise ValueError('NEXT: Run `orche wizard briefing --brief-id <ID> --input FILE`, '
                     f'show stdout verbatim{wait}, then re-run with `--brief-id <ID>`. '
                     'Use `--brief-id skip` only if the user explicitly asked to skip.')


def _dispatch(args):
    claim = None
    try:
        claim = _pre_dispatch(args)
        as_json = getattr(args, 'json', False)
        func = args.json_func if as_json else args.func
        if args.cmd in detach.COMMANDS and not getattr(args, 'dry_run', False):
            if args.detach:
                func = detach.json_detach if as_json else detach.cmd_detach
            else:
                func = detach.owned(func)
        return invoke(args, func)
    except (Exception, SystemExit) as exc:
        # Foreground commands also use SystemExit on success. Only undo a rejected
        # start, never a running job, a later launch or a re-rendered briefing.
        if (claim and (not isinstance(exc, SystemExit) or exc.code)
                and not (args.state and args.state.is_file())):
            path, token = claim
            with acquire_lock(path.with_suffix('.lock'), blocking=True):
                records = _briefings(path)
                row = records.get(args.brief_id, {})
                if row.get('used') == token:
                    del row['used']
                    atomic_write_json(path, records)
        args._report_id = bug_report.record(exc, args)
        raise


def main(argv=None):
    for stream in (sys.stdout, sys.stderr):
        try:
            if hasattr(stream, 'reconfigure'):
                stream.reconfigure(encoding='utf-8', errors='replace')
        except (AttributeError, OSError, ValueError):
            pass
    parser = _Parser(description="Standalone Orche-lite coordinator.")
    sub = parser.add_subparsers(dest="cmd", required=True)

    init = sub.add_parser('init', help='Create missing profiles without launching CLIs')
    init.add_argument('-n', '--dry-run', action='store_true', help='Preview without writing files')
    init.add_argument('--workflow', action='store_true', help='Also create missing workflow files')
    setup = init.add_mutually_exclusive_group()
    setup.add_argument('--pi-wake', choices=('install', 'remove', 'skip'),
                       help='Install, update, remove or skip the optional Pi wake extension')
    setup.add_argument('--add-cli', choices=profiles.AUTH_HINTS, help='Add one detected CLI profile')
    setup.add_argument('--skip-cli', choices=profiles.AUTH_HINTS, help='Skip this CLI hint permanently')
    for name, mode in profiles.REPEAT_MODES.items():
        init.add_argument('--' + name.replace('_', '-'), type=_repeat_count(mode), metavar='N|' + mode)
    init.add_argument('--parallel', choices=profiles.PARALLEL_CHOICES)
    init.add_argument('--briefing', choices=profiles.BRIEFING_CHOICES)
    init.add_argument('--permissions', choices=profiles.PERMISSION_CHOICES,
                      help='Set or change the worker permission choice')
    init.set_defaults(func=cmd_init)
    models = sub.add_parser('models', help='List available models for detected CLIs')
    models.set_defaults(func=cmd_models)
    from . import setup_wizard
    guided = sub.add_parser('setup', help='Show or advance one setup screen in chat')
    guided.add_argument('mode', nargs='?', default='auto', choices=setup_wizard.MODES)
    guided.add_argument('--lang', choices=('ko', 'en'))
    reply = guided.add_mutually_exclusive_group()
    reply.add_argument('--answer', help='The user reply to the current question')
    reply.add_argument('--propose', help='Propose model pairs for an unresolved reply; requires confirmation')
    guided.add_argument('--output', type=Path, metavar='FILE')
    guided.set_defaults(func=setup_wizard.run)
    wizard = sub.add_parser('wizard', help='Preview a single screen without advancing setup')
    wizard.add_argument('step', choices=[*SCREENS, 'briefing'])
    wizard.add_argument('--lang', choices=('ko', 'en'))
    wizard.add_argument('--output', type=Path, metavar='FILE')
    wizard.add_argument('--model', '--recommend', action='append', metavar='TOOL:MODEL')
    wizard.add_argument('--worker', action='append', metavar='TOOL:MODEL')
    wizard.add_argument('--catalog', type=Path, help='Create or reuse a temporary scan for this setup')
    views = wizard.add_mutually_exclusive_group()
    views.add_argument('--all-tools', action='store_true')
    views.add_argument('--tool', metavar='GROUP')
    wizard.add_argument('--item', action='append', metavar='TEXT',
                        help='Changed item line for step changed (without "- ")')
    wizard.add_argument('--pi-installed', action='store_true',
                        help='Add the Pi steering paragraph to step changed or the last line to done/help')
    wizard.add_argument('--single', action='store_true',
                        help='Omit the title number and Next/Finally wording for a single-item change')
    wizard.add_argument('--input', type=Path, metavar='FILE',
                        help='Briefing content JSON for step briefing')
    wizard.add_argument('--mode', choices=profiles.BRIEFING_CHOICES)
    wizard.add_argument('--brief-id', metavar='ID')
    wizard.set_defaults(func=cmd_wizard)
    setter = sub.add_parser('set', help='Save settings or role candidates and show the result screen')
    setter.add_argument('--permissions', choices=profiles.PERMISSION_CHOICES)
    setter.add_argument('--parallel', choices=profiles.PARALLEL_CHOICES)
    setter.add_argument('--briefing', choices=profiles.BRIEFING_CHOICES)
    setter.add_argument('--usage-display', choices=profiles.USAGE_DISPLAY_CHOICES)
    for name, mode in profiles.REPEAT_MODES.items():
        setter.add_argument('--' + name.replace('_', '-'), type=_repeat_count(mode),
                            metavar='N|' + mode)
    setter.add_argument('--role', action='append', metavar='ROLE=PROVIDER:MODEL[,PROVIDER:MODEL...]',
                        help='Replace the whole candidate list for ' + ', '.join(profiles.ROLE_NAMES))
    setter.add_argument('--pi-wake', choices=('install', 'skip'),
                        help='Also install the Pi wake extension (install) or skip it')
    setter.add_argument('--lang', choices=('ko', 'en'))
    setter.add_argument('--output', type=Path, metavar='FILE')
    setter.set_defaults(func=cmd_set)
    login = sub.add_parser('login', allow_abbrev=False, help='Sign in with the official CLI')
    login.add_argument('tool', choices=LOGIN_COMMANDS)
    login.add_argument('--lang', choices=('ko', 'en'))
    login.set_defaults(func=cmd_login)
    doctor = sub.add_parser('doctor', allow_abbrev=False, help='Check CLIs, profiles and login status')
    doctor.add_argument('--smoke', action='store_true', help='Send one model request (uses tokens)')
    doctor.add_argument('--profile', help='Configured profile required for --smoke')
    doctor.set_defaults(func=cmd_doctor)
    sub.add_parser("profiles").set_defaults(func=cmd_profiles)
    guard = sub.add_parser('hooks', help='Manage optional session guard hooks')
    guard.add_argument('action', nargs='?', choices=('status', 'install', 'remove', 'skip'), default='status')
    guard.add_argument('--harness', choices=hooks.HARNESSES + ('all',))
    guard.add_argument('-n', '--dry-run', action='store_true')
    guard.set_defaults(func=cmd_hooks)
    add_json(guard, cmd_hooks)
    p_usage = sub.add_parser('usage')
    p_usage.add_argument('--since-hours', type=float)
    p_usage.add_argument('--lang', choices=('ko', 'en'))
    display = p_usage.add_mutually_exclusive_group()
    for mode in profiles.USAGE_DISPLAY_CHOICES:
        display.add_argument('--' + mode, dest='usage_display', action='store_const', const=mode)
    p_usage.set_defaults(func=cmd_usage)
    report = sub.add_parser('bug-report', allow_abbrev=False, help='Preview a public bug report')
    report.add_argument('report_id', nargs='?', metavar='ID')
    report.add_argument('--send', metavar='ID')
    report.add_argument('--hash', metavar='H')
    report.add_argument('--lang', choices=('ko', 'en'))
    report.set_defaults(func=bug_report.command)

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
    add_input(p_steer, 'state', type=Path, required=False)
    add_input(p_steer, 'message', '-m', required=False)
    p_steer.add_argument('--step')
    p_steer.add_argument('--worker', help='Target one worker by ID (ask, debate or batch)')
    p_steer.add_argument('--run-id')
    p_steer.add_argument('--replace', action='store_true',
                         help='For a tool without resume: stop the worker and restart on its files')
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
    p_watch.add_argument('--lang', choices=('ko', 'en'))
    p_watch.set_defaults(func=lambda args: watch(args.once, show_all=args.show_all,
                                                 lang=args.lang or _wizard_language()))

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
    p_debate.add_argument('--rounds', type=_repeat_count('until-agreed'), metavar='N|until-agreed',
                          default=api._DEFAULT_ROUNDS)
    p_debate.add_argument('--timeout', type=int, default=180)
    for command in (p_ask, p_debate, batch):
        command.add_argument('--max-usage', type=float)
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
    for execution in (p_run, p_rp, batch):
        execution.add_argument('--planned', action='store_true',
                               help='Start a next step already listed in the approved briefing')
    for execution in (p_ask, p_debate, p_run, p_rp, batch, launch):
        execution.add_argument('--brief-id', metavar='ID')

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
    unhandled = None
    try:
        if getattr(args, 'json', False):
            return run_json(args.cmd, lambda: _dispatch(args))
        if (args.cmd == 'set' or (args.cmd == 'init' and not args.dry_run)
                or (args.cmd == 'wizard' and args.step not in ('help', 'briefing'))):
            if readable_exists(profiles.default_home() / setup_wizard.PENDING):
                print('Setup pending. Resume with `orche setup`.', file=sys.stderr)
                return 2
        return _dispatch(args) or 0
    except PermissionError as exc:
        ko = (getattr(args, 'lang', None) or _wizard_language()) == 'ko'
        if isinstance(exc, ReadDenied):
            if Path(exc.filename).name == setup_wizard.PENDING:
                message = ('설정 진행 파일을 읽을 수 없어 멈췄습니다. 파일은 바꾸지 않았습니다. 설정을 시작한 AI 도구에서 이어서 진행해 주세요. 파일: ' if ko else
                           "Setup stopped because its progress file can't be read. The file was not changed. Continue in the AI tool where you started setup. File: ")
            else:
                message = ('프로필 파일을 읽을 수 없어 멈췄습니다. 파일은 바꾸지 않았습니다. 설정을 만든 AI 도구에서 실행해 주세요. 파일: ' if ko else
                           "Stopped because the profiles file can't be read. The file was not changed. Run in the AI tool that created your settings. File: ")
            message += exc.filename
        elif args.cmd in ('setup', 'set', 'init'):
            message = ('파일 쓰기가 차단되었습니다. 쓰기 가능한 환경이나 샌드박스 밖에서 다시 실행해 주세요.' if ko else
                       'Write access was blocked. Run with write access or outside the sandbox.')
        else:
            message = f'{args.cmd}: {exc}'
        print(message, file=sys.stderr)
        return 2
    except api.LiteOrcheError as exc:
        prefix = '' if exc.code == 'git_error' else f'{args.cmd}: '
        print(f'{prefix}{exc.message}', file=sys.stderr)
        return exc.exit_code
    except HANDLED_ERRORS as exc:
        prefix = '' if isinstance(exc, GitError) else f'{args.cmd}: '
        print(f'{prefix}{exc}', file=sys.stderr)
        return classify(exc)[0]
    except Exception as exc:
        unhandled = exc
        raise
    finally:
        # Outside run_json's recorder, after all handled error messages.
        if getattr(args, '_report_id', None):
            bug_report.show(args._report_id, getattr(args, 'lang', None), unhandled)
