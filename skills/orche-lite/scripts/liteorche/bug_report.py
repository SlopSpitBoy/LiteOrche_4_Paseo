"""Opt-in public issues. Only allowlisted fields cross the crash boundary."""

import ast
from functools import lru_cache
import hashlib
import json
import os
from pathlib import Path
import platform
import re
import secrets
import subprocess
import sys
from urllib.parse import urlencode

from . import __version__, api, orchestration as engine, profiles, runtime
from .platform_compat import acquire_lock, atomic_write_json, resolve_safe_executable

REPO = 'github.com/SlopSpitBoy/Orche-lite'
ISSUES = 'https://' + REPO + '/issues'
EMAIL = 'spitslopboy@gmail.com'
ERRORS = (KeyError, TypeError, AttributeError, IndexError, AssertionError, NameError,
          UnboundLocalError, RecursionError)
COMMANDS = frozenset('''init models setup wizard set doctor profiles hooks usage approve cancel
    steer status run-id watch launch send wait inspect reply snapshot check-files archive
    cleanup lock run-batch peek ask debate run run-parallel merge clean'''.split())
MODULES = '''_debate api child cli detach git_checks hook_guard hooks model_scan orchestration
    parallel_run pi_wake platform_compat profiles run_stats runtime setup_wizard steer supervisor
    usage wake watch wizard_text worktrees providers.agy providers.base providers.claude
    providers.codex providers.gemini providers.generic providers.pi'''.split()
FILES = {name: Path(__file__).parent.joinpath(*name.split('.')).with_suffix('.py')
         for name in MODULES}
BY_PATH = {path: name for name, path in FILES.items()}
ID = re.compile('[0-9a-f]{12}')
VERSION = r'[0-9]{1,5}(?:\.[0-9]{1,5}){0,3}'


@lru_cache(None)
def _functions(module):
    # Neither the traceback nor a saved report can introduce new names.
    tree = ast.parse(FILES[module].read_bytes())
    return {node.name for node in ast.walk(tree)
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))}


# Only these constructors validate a plan or batch file, not every __init__.
INPUT_READERS = {cls.__init__.__code__ for cls in (engine.Run, engine.ParallelRun, engine.Batch)}


def _failure(exc):
    traces, seen = [], set()
    while isinstance(exc, (SystemExit, api.LiteOrcheError)):
        if id(exc) in seen:
            return None
        seen.add(id(exc))
        traces.append(exc.__traceback__)
        exc = exc.__context__ if isinstance(exc, SystemExit) else exc.__cause__
    if type(exc) not in ERRORS:
        return None

    frames = []
    for tb in (*traces, exc.__traceback__):
        while tb:
            code = tb.tb_frame.f_code
            module = BY_PATH.get(Path(code.co_filename))
            name = code.co_name
            if (code in INPUT_READERS or module == 'profiles' or (module, name) in {
                    ('detach', '_validate'), ('providers.generic', 'validate_spec'),
                    ('child', 'validate_step')}):
                return None
            if type(exc) is TypeError and (module, name) == ('providers.base', '__post_init__'):
                return None
            if module and name in _functions(module):
                frames.append(module + '.' + name)
            tb = tb.tb_next
    return type(exc).__name__, frames[-16:]


def remember_step_failure(run, exc):
    """Keep only the first reportable cause, never in a saved step or result."""
    try:
        if run._step_cause is None and _failure(exc):
            run._step_cause = exc
    except Exception:
        pass  # Reporting must not change how the step finishes.


def _environment():
    if sys.platform == 'win32':
        system, release = 'Windows', '.'.join(map(str, sys.getwindowsversion()[:3]))
    elif sys.platform == 'darwin':
        system, release = 'macOS', platform.mac_ver()[0]
    else:
        system, release = 'Linux', os.uname().release
    # Kernel release suffixes can contain private build or machine names.
    version = re.match(VERSION, release)
    return dict(orche=__version__, python='.'.join(map(str, sys.version_info[:3])),
                os=system + (' ' + version.group() if version else ''))


def _valid(row):
    if not isinstance(row, dict) or set(row) != {
            'id', 'state', 'orche', 'python', 'os', 'command', 'provider', 'error', 'frames'}:
        return False
    if not all(isinstance(value, str) for key, value in row.items() if key != 'frames'):
        return False
    if not (ID.fullmatch(row['id']) and row['state'] in ('new', 'unknown', 'sent')
            and re.fullmatch(VERSION, row['orche']) and re.fullmatch(VERSION, row['python'])
            and re.fullmatch(r'(Windows|macOS|Linux)( ' + VERSION + ')?', row['os'])
            and row['command'] in COMMANDS and row['provider'] in profiles.BUILTIN_PROVIDERS | {'generic'}
            and row['error'] in {kind.__name__ for kind in ERRORS}
            and isinstance(row['frames'], list) and len(row['frames']) <= 16):
        return False
    for frame in row['frames']:
        if not isinstance(frame, str):
            return False
        module, _, name = frame.rpartition('.')
        if module not in FILES or name not in _functions(module):
            return False
    return True


def _recent(path):
    try:
        rows = json.loads(path.read_text(encoding='utf-8'))
    except FileNotFoundError:
        return []
    return [row for row in rows if _valid(row)]


def _sent(rows, row):
    # The issue title includes the fingerprint of the complete public body.
    title = _issue(row)[0]
    return next((r for r in rows if r['state'] == 'sent' and _issue(r)[0] == title), None)


def record(exc, args):
    """Best effort only. Never change the exception or the command's result."""
    try:
        if args.cmd not in COMMANDS:
            return None
        failure = _failure(exc)
        if not failure:
            return None
        provider = getattr(args, 'provider', None)
        error, frames = failure
        row = dict(_environment(), id=secrets.token_hex(6), state='new', command=args.cmd,
                   provider=provider if provider in profiles.BUILTIN_PROVIDERS else 'generic',
                   error=error, frames=frames)
        if not _valid(row):
            return None
        path = runtime.runtime_root() / 'crashes' / 'recent.json'
        with acquire_lock(path.with_suffix('.lock'), blocking=True):
            rows = _recent(path)
            sent = _sent(rows, row)
            if sent:
                return sent['id']
            atomic_write_json(path, [row] + rows[:2])
        return row['id']
    except Exception:
        return None


def _issue(row):
    body = 'Orche-lite: {orche}\nOS: {os}\nPython: {python}'.format(**row)
    if 'error' not in row:
        return '[bug]', body
    stack = ' -> '.join(row['frames']) or '-'
    body += '\nCommand: {command}\nProvider: {provider}\nException: {error}\nCall path: '.format(**row) + stack
    fingerprint = hashlib.sha256(body.encode()).hexdigest()[:12]
    return f"[bug] {row['error']} in {row['command']} ({fingerprint})", body


def _unknown_send(ko):
    return ('전송 결과를 확인할 수 없습니다. 재시도하지 말고 이슈 목록을 확인하세요.' if ko else
            'Send result unknown. Do not retry. Check the issue list:')


def notice(report_id, lang=None, *, brief=False):
    """Render only the validated local record, without looking up an account."""
    from .cli import _wizard_language
    try:
        rows = _recent(runtime.runtime_root() / 'crashes' / 'recent.json')
        row = next(r for r in rows if r['id'] == report_id)
        ko = (lang or _wizard_language()) == 'ko'
        if row['state'] == 'unknown':
            return _unknown_send(ko) + ' ' + ISSUES
        if _sent(rows, row):
            return '이미 제보한 orche 내부 오류입니다.' if ko else 'This internal orche error was already reported.'
        command = f'orche bug-report {report_id}'
        if brief:
            return 'NEXT: (AI) ' + ('내부 오류 제보 미리보기: ' if ko else 'Preview a bug report: ') + command
        if ko:
            return (f'\norche 내부 오류입니다. 해당 버그를 GitHub 이슈나 이메일({EMAIL})로 보고해 주시면 개발에 도움이 됩니다.\n\n'
                    '연결해둔 GitHub 계정이 있으시면 자동으로 양식에 맞춰 이슈보고를 할 수 있습니다.\n\n'
                    '개인정보나 민감한 정보는 자동으로 제외되며, 보내기 전에 전문을 먼저 보여드리고 게시 허락을 받습니다.\n\n'
                    '연결된 계정이 없으면 이메일 전송이나 GitHub 수동 게시를 위한 링크, 제목, 내용을 바로 복사할 수 있게끔 출력해드립니다.\n\n'
                    '아직 아무것도 전송하지 않았습니다. 혹시 이슈 보고를 하시겠어요?\n---\n'
                    'NEXT: (AI) 무슨 오류가 났는지 짧게 설명한 뒤, 위의 "orche 내부 오류"부터 질문까지를 줄바꿈 포함해 요약·생략·바꿔 말하기 없이 글자 그대로 복사해 보여주고 답을 기다리세요. '
                    f'동의하면 직접 실행: {command}')
        return (f'\nInternal orche error. Reporting this bug via GitHub issue or email ({EMAIL}) helps development.\n\n'
                'If you have a connected GitHub account, the issue can be formatted and submitted automatically.\n\n'
                'Personal or sensitive data is excluded automatically, and you will see the full text for approval before anything is sent.\n\n'
                'If no account is connected, we will output a prefilled GitHub link along with the title and body ready to copy for email or manual posting.\n\n'
                'Nothing has been sent yet. Would you like to report this issue?\n---\n'
                'NEXT: (AI) Briefly explain what failed, then copy the text from "Internal orche error" through the question verbatim—preserving line breaks and without summarizing, omitting, or paraphrasing—and wait. '
                f'If the user agrees, run this yourself: {command}')
    except Exception:
        return ''  # An expired or unreadable record must not hide the original error.


def show(report_id, lang, unhandled):
    def emit():
        try:
            text = notice(report_id, lang)
            if text:
                print(text, file=sys.stderr)
        except Exception:
            pass

    if unhandled is None:
        emit()
        return
    # Let Python print the original traceback, including frames above main().
    previous = sys.excepthook

    def after_traceback(kind, value, tb):
        sys.excepthook = previous
        previous(kind, value, tb)
        if value is unhandled:
            emit()

    sys.excepthook = after_traceback


def _gh(exe, env, *args, body=None):
    result = subprocess.run([exe, *args], env=env, shell=False, timeout=15,
                            input=body.encode('utf-8') if body is not None else None,
                            stdin=subprocess.DEVNULL if body is None else None,
                            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, check=True)
    return result.stdout.decode('utf-8').strip()


def _account():
    env = {k: v for k, v in os.environ.items() if k.upper() not in {
        'GH_TOKEN', 'GITHUB_TOKEN', 'GH_ENTERPRISE_TOKEN', 'GITHUB_ENTERPRISE_TOKEN',
        'GH_HOST', 'GH_REPO', 'GH_DEBUG'}}
    env.update(GH_PROMPT_DISABLED='1', GH_NO_UPDATE_NOTIFIER='1')
    try:
        exe = resolve_safe_executable('gh', env=env)
        if any(path.suffix.lower() in ('.cmd', '.bat') for path in (Path(exe), Path(exe).resolve())):
            return None
        status = _gh(exe, env, 'auth', 'status', '--hostname', 'github.com', '--active', '--json', 'hosts')
        account, = json.loads(status)['hosts']['github.com']
        login = account['login']
        if (account.get('host', 'github.com') == 'github.com'
                and account['active'] is True and account['state'] == 'success'
                and re.fullmatch(r'[a-zA-Z0-9](?:[a-zA-Z0-9-]{0,37}[a-zA-Z0-9])?', login)):
            return exe, env, login
    except (OSError, ValueError, KeyError, TypeError, RuntimeError, subprocess.SubprocessError):
        pass
    return None


def _report(args, path, ko):
    sending = args.send is not None
    if sending != (args.hash is not None) or (sending and args.report_id is not None):
        print('전송 형식:' if ko else 'To send:', 'orche bug-report --send ID --hash H')
        return 2
    requested = args.send if sending else args.report_id
    rows = _recent(path)
    row = next((r for r in rows if requested is None or r['id'] == requested), None)
    title, body = _issue(row or _environment())
    url = ISSUES + '/new?' + urlencode(dict(title=title, body=body))
    if not row:
        print(body, url, sep='\n')
        return 2 if sending else 0
    unknown = _unknown_send(ko)
    if row['state'] != 'new':
        sent = '이미 전송했습니다.' if ko else 'Already sent.'
        print(sent if row['state'] == 'sent' else unknown, ISSUES)
        return 1 if sending else 0

    account = _account()
    login = account[2] if account else ''
    # Approval is specific to this occurrence, destination, identity and exact UTF-8 content.
    digest = hashlib.sha256('\0'.join((row['id'], REPO, login, title, body)).encode()).hexdigest()
    if not sending:
        print('공개 저장소:' if ko else 'Public repository:', REPO)
        print('게시 계정:' if ko else 'Posting account:', login or ('확인 불가' if ko else 'unknown'))
        print('```text')
        print('제목:' if ko else 'Title:', title)
        print('본문:' if ko else 'Body:', body, sep='\n')
        print('```')
    if not account:
        print('GitHub에서 직접 검토하세요:' if ko else 'Review manually on GitHub:', url)
        print(f'이메일로 보내시려면 위 제목과 본문을 {EMAIL}으로 복사해 보내주세요.' if ko
              else f'Or copy the title and body above and email them to {EMAIL}.')
        return 1 if sending else 0
    if not sending:
        command = f"orche bug-report --send {row['id']} --hash {digest}"
        if ko:
            print(f'이대로 GitHub에 보내도 될까요? (이메일로 직접 보내시려면 위 제목과 본문을 {EMAIL}으로 복사해 보내주세요.)\n---\n'
                  'NEXT: (AI) 위의 "공개 저장소"부터 질문까지만 요약·생략·바꿔 말하기 없이 글자 그대로 복사해 보여주고 답을 기다리세요. '
                  f'이 화면을 본 사용자가 보내라고 답한 뒤에만 직접 실행: {command}')
        else:
            print(f'Send this publicly to GitHub as shown? (To send by email instead, copy the title and body above to {EMAIL}.)\n---\n'
                  'NEXT: (AI) Copy only the text from "Public repository" through the question verbatim—do not summarize, omit, or paraphrase—and wait. '
                  f'Run this yourself only if the user approves sending after seeing this preview: {command}')
        return 0
    if args.hash != digest:
        print('미리보기와 다릅니다. 다시 확인하세요.' if ko else 'Preview mismatch. Preview again.')
        return 2

    # Persist the fence before starting gh. Even a killed process must not post twice.
    row['state'] = 'unknown'
    atomic_write_json(path, rows)
    try:
        link = _gh(*account[:2], 'issue', 'create', '--repo', REPO, '--title', title,
                   '--body-file', '-', body=body)
        if re.fullmatch(re.escape(ISSUES) + r'/[1-9][0-9]*', link):
            row['state'] = 'sent'
            atomic_write_json(path, rows)
            print('전송했습니다:' if ko else 'Sent:', link)
            return 0
    except (OSError, ValueError, subprocess.SubprocessError):
        pass
    print(unknown, ISSUES)
    return 1


def command(args):
    from .cli import _wizard_language
    ko = (args.lang or _wizard_language()) == 'ko'
    try:
        path = runtime.runtime_root() / 'crashes' / 'recent.json'
        with acquire_lock(path.with_suffix('.lock'), blocking=True):
            return _report(args, path, ko)
    except (OSError, ValueError, TypeError, RecursionError):
        print('제보 기록을 사용할 수 없습니다.' if ko else 'Bug report storage unavailable.')
        return 1
