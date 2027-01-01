"""Read-only live view of workers for ``watch``.

Reads run records and queries Git for branch names. Records may be missing,
partial or malformed while workers are writing them.
"""

import datetime
from functools import lru_cache
import json
import os
import re
import shutil
import subprocess
import sys
import time
import unicodedata

from . import runtime as rt
from .platform_compat import clean_env, redact, resolve_safe_executable, secret_values
from .supervisor import process_start_time

REFRESH_SECONDS = 2
KEEP_SECONDS = 300
FAILED_KEEP_SECONDS = 1800
NARROW_COLUMNS = 70
WAITING_EXPIRE_SECONDS = 1800
_STATE_BYTES = 4 * 1024 * 1024
_TAIL_BYTES = 64 * 1024

_ACTIVE = (rt.STARTING, rt.RUNNING, rt.WAITING_PERMISSION)
_WAITING = (rt.WAITING_PERMISSION, rt.RETRY_WITH_APPROVAL, rt.WAITING_INPUT)
_ORDER = ('waiting', 'starting', 'running', 'stale', 'failed', 'crashed', 'cancelled', 'done')
_TOOL_NAME_RE = re.compile(r'[A-Za-z0-9_.:-]{1,40}')
_VERBS = {
    'read': ('read', 'read_file', 'view_file', 'view', 'read_many_files', 'notebookread'),
    'edit': ('edit', 'multiedit', 'write', 'write_file', 'write_to_file', 'replace',
             'replace_file_content', 'multi_replace_file_content', 'notebookedit',
             'apply_patch', 'file_change'),
    'run command': ('bash', 'shell', 'powershell', 'run_command', 'run_shell_command',
                    'command_execution', 'exec_command'),
    'search': ('grep', 'glob', 'search', 'find', 'grep_search', 'search_file_content',
               'find_by_name', 'codebase_search'),
}
_PATH_KEYS = ('file_path', 'path', 'absolute_path', 'notebook_path', 'filename',
              'target_file', 'TargetFile', 'AbsolutePath')


def _text(value):
    return value if isinstance(value, str) else ''


def _dict(value):
    return value if isinstance(value, dict) else {}


def _clean(value):
    """One printable line: no control, format or line separator characters."""
    value = unicodedata.normalize('NFC', str(value))
    return ''.join(' ' if c in '\t\r\n' else c for c in value
                   if c in '\t\r\n' or unicodedata.category(c)[0] != 'C'
                   and unicodedata.category(c) not in ('Zl', 'Zp'))


def _columns(char):
    if unicodedata.combining(char):
        return 0
    return 2 if unicodedata.east_asian_width(char) in ('W', 'F') else 1


def _width(text):
    return sum(map(_columns, text))


def _fit(text, width, pad=False):
    text = _clean(text)
    used = _width(text)
    if used > width:
        mark = '…' if width > 1 else ''
        used, kept = len(mark), []
        for char in text:
            if used + _columns(char) > width:
                break
            kept.append(char)
            used += _columns(char)
        text = ''.join(kept) + mark
    return text + ' ' * max(0, width - used) if pad else text


# One column each, so replacing them never changes a fitted line's width.
_ASCII = {'●': '*', '✗': 'x', '✓': 'v', '·': '-', '…': '~', '├': '|', '└': '`', '█': '#', '░': '.'}


def _symbols(stream):
    """``str.translate`` table for the symbols this stream cannot print."""
    table = {}
    for symbol, plain in _ASCII.items():
        try:
            symbol.encode(getattr(stream, 'encoding', None) or 'utf-8')
        except (UnicodeError, LookupError):
            table[ord(symbol)] = plain
    return table


def _use_color(stream):
    return bool(stream.isatty() and not os.environ.get('NO_COLOR') and _enable_ansi())


def _paint(text, color):
    code = {'dim': 2, 'red': 31, 'green': 32, 'yellow': 33, 'blue': 34}[color]
    return '\x1b[%dm%s\x1b[0m' % (code, text)


def _load(path):
    try:
        with path.open('rb') as stream:
            data = stream.read(_STATE_BYTES + 1)
        return _dict(json.loads(data.decode('utf-8'))) if len(data) <= _STATE_BYTES else {}
    except (OSError, ValueError, RecursionError):
        return {}


def _tail_events(path):
    try:
        with path.open('rb') as stream:
            start = max(0, stream.seek(0, os.SEEK_END) - _TAIL_BYTES)
            stream.seek(start)
            lines = stream.read(_TAIL_BYTES).split(b'\n')
    except OSError:
        return []
    events = []
    # The last piece is unfinished; the first one may start mid-line.
    for line in lines[1 if start else 0:-1]:
        try:
            events.append(_dict(json.loads(line.decode('utf-8'))))
        except (ValueError, RecursionError):
            continue
    return events


def _time(value):
    try:
        parsed = datetime.datetime.fromisoformat(_text(value).replace('Z', '+00:00'))
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=datetime.timezone.utc)


def _pid_alive(pid):
    if os.name == 'nt':  # os.kill would terminate the process here.
        import ctypes
        from ctypes import wintypes
        kernel = ctypes.WinDLL('kernel32', use_last_error=True)
        kernel.OpenProcess.restype = wintypes.HANDLE
        handle = kernel.OpenProcess(0x1000, False, pid)
        if not handle:
            return ctypes.get_last_error() == 5  # access denied: it exists
        handle = wintypes.HANDLE(handle)
        try:
            code = wintypes.DWORD()
            return (not kernel.GetExitCodeProcess(handle, ctypes.byref(code))
                    or code.value == 259)
        finally:
            kernel.CloseHandle(handle)
    try:
        os.kill(pid, 0)
    except (ProcessLookupError, PermissionError):
        return False  # The supervisor ran as this user, so EPERM means a reused PID.
    except (OSError, OverflowError):
        pass
    return True


def _mac_start_time(pid):
    """Start time in the saved ``ps lstart`` form, without running ``ps``."""
    import ctypes
    info = ctypes.create_string_buffer(136)  # struct proc_bsdinfo
    try:
        libproc = ctypes.CDLL('/usr/lib/libproc.dylib')
        if libproc.proc_pidinfo(pid, 3, ctypes.c_uint64(0), info, len(info)) != len(info):
            return None
    except (OSError, AttributeError):
        return None
    seconds = ctypes.c_uint64.from_buffer(info, 120).value  # pbi_start_tvsec
    return datetime.datetime.fromtimestamp(seconds, datetime.timezone.utc).replace(tzinfo=None)


def _start_changed(pid, saved, *, unknown=False):
    """Whether the PID now belongs to another process. Never launches one."""
    if sys.platform == 'darwin':
        current = _mac_start_time(pid)
        try:
            saved = datetime.datetime.strptime(_text(saved), '%a %b %d %H:%M:%S %Y')
        except ValueError:
            return unknown
    elif sys.platform.startswith('linux') or os.name == 'nt':
        current = process_start_time(pid)
    else:
        return unknown
    return unknown if current is None else current != saved


def _supervisor_dead(state):
    pid = state.get('supervisor_pid')
    if type(pid) is not int or not 0 < pid < 2 ** 31:
        return False
    if not _pid_alive(pid):
        return True
    saved = state.get('supervisor_start_time')
    return bool(saved) and _start_changed(pid, saved)


def _describe_tool(name, tool_input):
    """Tool verb and file base name only; never command text or other inputs."""
    name = _text(name)
    if not _TOOL_NAME_RE.fullmatch(name):
        name = ''
    verb = next((verb for verb, names in _VERBS.items() if name.lower() in names), None)
    if verb == 'run command':
        return verb
    verb = verb or name or 'tool'
    for key in _PATH_KEYS:
        path = _text(_dict(tool_input).get(key))
        base = re.split(r'[\\/]', path.rstrip('\\/'))[-1]
        if base:
            return '%s: %s' % (verb, base)
    return verb


def _tool_of(data):
    if data.get('type') == 'command_execution' or ('command' in data and not data.get('tool_name')):
        return 'run command'
    return _describe_tool(data.get('tool_name'), data.get('tool_input'))


def _action(worker_dir, state, label, ids=None, *, verifying=False):
    if verifying:
        return 'verify'
    status = state.get('status')
    if status == rt.WAITING_INPUT and ids is None:
        return 'needs input'
    started = _text(state.get('started_at'))
    events = [event for event in _tail_events(worker_dir / 'events.jsonl')
              if _text(event.get('ts')) >= started]
    if label == 'waiting':
        if ids is not None:
            ids.update(worker_id=worker_dir.name, attempt_id=state.get('attempt_id'),
                       request_id=state.get('permission_request_id') or state.get('attempt_id'))
        for event in reversed(events):
            data = _dict(event.get('data'))
            denials = data.get('permission_denials')
            if event.get('type') == 'PERMISSION_DENIED':
                req = data.get('req_id')
                data = _dict(data.get('request'))
            elif isinstance(denials, list) and denials:
                data = _dict(denials[0])
                req = data.get('tool_use_id')
            elif event.get('type') == 'PERMISSION_REQUEST':
                req = data.get('request_id')
            else:
                continue
            if ids is not None and req and status != rt.WAITING_PERMISSION:
                ids['request_id'] = str(req)
            # Claude's raw control request nests the tool under "request".
            data = _dict(data.get('request')) or data
            if 'input' in data:
                data = dict(data, tool_input=data['input'])
            return 'needs permission: ' + _tool_of(data)
        return 'needs permission'
    if label not in ('starting', 'running'):
        return ''
    for event in reversed(events):
        if event.get('type') == 'TOOL_CALL':
            return _tool_of(_dict(event.get('data')))
    return ''


def _retried(worker_dir, attempt):
    try:
        return (worker_dir / 'control' / ('retry-' + rt._component(attempt))).stat().st_size > 0
    except (OSError, ValueError, TypeError):
        return False


def _verifying(worker_dir, attempt, now):
    marker = _load(worker_dir / 'verifying.json')
    if not attempt or marker.get('attempt_id') != attempt:
        return False
    expires = _time(marker.get('expires_at'))
    pid, saved = marker.get('pid'), marker.get('process_start_time')
    return (expires is not None and expires > now and type(pid) is int and 0 < pid < 2 ** 31
            and bool(saved) and _pid_alive(pid) and not _start_changed(pid, saved, unknown=True))


def _worker(worker_dir, now):
    state = _load(worker_dir / 'state.json')
    status = _text(state.get('status'))
    if not status:
        return None
    attempt = _text(state.get('attempt_id'))
    verifying = _verifying(worker_dir, attempt, now)
    if verifying:
        label = 'running'
    elif status in _ACTIVE and _supervisor_dead(state):
        label = 'stale'
    elif status == rt.RETRY_WITH_APPROVAL and _retried(worker_dir, attempt):
        label = 'done'  # The approval was already given.
    elif status in _WAITING:
        label = 'waiting'
    else:
        label = {rt.COMPLETED: 'done'}.get(status, status.lower())
    if label not in _ORDER:
        return None
    return dict(dir=worker_dir, state=state, label=label, attempt=attempt, verifying=verifying,
                archived=(worker_dir / 'archived.json').exists(),
                started=_time(state.get('started_at')),
                ended=_time(state.get('ended_at')) or _time(state.get('updated_at')))


def _waiting_expired(worker, now):
    return (worker['label'] == 'waiting'
            and _text(worker['state'].get('status')) in (rt.RETRY_WITH_APPROVAL, rt.WAITING_INPUT)
            and worker['ended'] is not None
            and (now - worker['ended']).total_seconds() > WAITING_EXPIRE_SECONDS)


@lru_cache(maxsize=256)
def _branch(cwd):
    if not cwd:
        return '-'
    fallback = os.path.basename(os.path.normpath(cwd)) or '-'
    try:
        git = resolve_safe_executable('git', cwd=cwd)
        result = subprocess.run([git, '-C', cwd, 'symbolic-ref', '--quiet', '--short', 'HEAD'],
                                env=clean_env(), capture_output=True, text=True,
                                encoding='utf-8', errors='replace', timeout=0.5)
        if result.returncode == 0 and result.stdout.strip():
            return result.stdout.strip()
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError):
        pass
    return fallback


def _short_model(raw):
    model = _text(raw).rsplit('/', 1)[-1].strip()
    model = re.sub(r'-\d{8}$', '', model)
    model = re.sub(r'-(?:low|medium|high|xhigh)$', '', model)
    claude = re.fullmatch(r'claude-(sonnet|opus|haiku)-(\d+(?:[-.]\d+)?)', model)
    if claude:
        return claude[2].replace('-', '.') + ' ' + claude[1]
    if model.startswith(('gpt-', 'gemini-')):
        model = model.split('-', 1)[1].replace('-', ' ')
    return model or '-'


def collect(root, watch_started, now, *, show_all=False):
    """Visible workers, most urgent first."""
    rows = []
    try:
        runs = list((root / 'runs').iterdir())
    except OSError:
        return rows
    for run in runs:
        try:
            directories = list((run / 'workers').iterdir())
        except OSError:
            continue
        workers = [worker for directory in directories if (worker := _worker(directory, now))]
        active = [w for w in workers if show_all or not w['archived'] or w['label'] in ('starting', 'running')]
        live = any(w['label'] in ('starting', 'running')
                   or (w['label'] == 'waiting' and not _waiting_expired(w, now))
                   for w in active)
        ends = [w['ended'] for w in active if w['ended']]
        old_run = not live and (not ends or max(ends) < watch_started)
        for worker in workers:
            label, ended = worker['label'], worker['ended']
            age = (now - ended).total_seconds() if ended else None
            if not show_all:
                # ask and debate archive a worker as soon as it succeeds.
                if worker['archived'] and label not in ('starting', 'running', 'done'):
                    continue
                if label == 'done' and (age is None or age > KEEP_SECONDS):
                    continue
                if (label in ('failed', 'crashed', 'cancelled')
                        and (age is None or age > FAILED_KEEP_SECONDS)):
                    continue
                if label == 'stale' and (old_run or (age is not None and age > KEEP_SECONDS)):
                    continue
                if _waiting_expired(worker, now):
                    continue
            rows.append(worker)
    rows.sort(key=lambda w: (_ORDER.index(w['label']),
                             w['started'].timestamp() if w['started'] else 0, str(w['dir'])))
    secrets = secret_values(os.environ)
    for row in rows:
        launch = {}
        try:
            launch = _load(row['dir'] / ('launch-%s.json' % rt._component(row['attempt'])))
        except ValueError:
            pass
        spec = _dict(launch.get('spec'))
        provider = _text(launch.get('provider_name')) or _text(row['state'].get('provider'))
        name = _text(spec.get('provider')) or provider or '?'
        model = _text(launch.get('model')) or _text(row['state'].get('model'))
        if name == provider and model:
            name = provider + '/' + model
        raw_status = _text(row['state'].get('status'))
        if raw_status in (rt.RETRY_WITH_APPROVAL, rt.WAITING_INPUT) and row['ended']:
            end = row['ended']
        else:
            end = row['ended'] if row['label'] not in ('starting', 'running', 'waiting') else now
        elapsed = '--:--'
        if row['started'] and end:
            elapsed = '%02d:%02d' % divmod(max(0, int((end - row['started']).total_seconds())), 60)
        allow = spec.get('allow')
        target, more = '', 0
        if isinstance(allow, list) and allow and _text(allow[0]):
            # Redact the whole path first: a secret may contain a separator.
            target = re.split(r'[\\/]', redact(allow[0], secrets).rstrip('\\/'))[-1]
            more = len(allow) - 1
        phase = 'verify' if row['verifying'] else _text(spec.get('phase'))
        nested = re.fullmatch(r'(child|worker|fix|review) [0-5]/[1-5]', phase)
        fields = dict(title=_text(spec.get('step_title')) or _text(spec.get('title')) or '-',
                      phase=phase if nested or phase in ('impl', 'fix', 'review', 'ask', 'debate', 'verify') else '-',
                      model=_short_model(model), branch=_branch(_text(spec.get('cwd'))), target=target,
                      action=_action(row['dir'], row['state'], row['label'], row if nested else None,
                                     verifying=row['verifying']))
        if show_all:
            fields['worker'] = row['dir'].name
        left = None
        keep = {'done': KEEP_SECONDS, 'failed': FAILED_KEEP_SECONDS,
                'crashed': FAILED_KEEP_SECONDS, 'cancelled': FAILED_KEEP_SECONDS}.get(row['label'])
        if not show_all and keep and row['ended']:
            left = max(1, -int(-(keep - (now - row['ended']).total_seconds()) // 60))
        row.update(name=name, step=_text(spec.get('step_id')) or '-', elapsed=elapsed,
                   more=more, minutes_left=left, **redact(fields, secrets))
    return rows


_STATUS = {'waiting': 'waiting', 'starting': 'running', 'running': 'running', 'stale': 'stopped',
           'failed': 'failed', 'crashed': 'failed', 'cancelled': 'cancelled', 'done': 'done'}
_MARKS = {'waiting': ('!', 'yellow'), 'running': ('●', 'blue'), 'failed': ('✗', 'red'),
          'done': ('✓', 'green'), 'cancelled': ('-', 'yellow'), 'stopped': ('-', 'red')}
_WORDS = {
    'ko': {
        'title': 'Orche-lite 작업 현황', 'refresh': '%d초마다 새로고침',
        'waiting': '대기', 'running': '진행', 'failed': '실패', 'done': '완료',
        'cancelled': '취소', 'stopped': '중단',
        'impl': '구현', 'review': '리뷰', 'fix': '수정', 'ask': '질문', 'debate': '토론',
        'child': '지휘', 'worker': '작업', 'verify': '검증',
        'permission': '허락을 기다리는 중', 'input': '답변을 기다리는 중',
        'allow': {'read': '파일 읽기 허락을 기다리는 중', 'edit': '파일 수정 허락을 기다리는 중',
                  'run command': '명령 실행 허락을 기다리는 중', 'search': '검색 허락을 기다리는 중'},
        'allow_other': '%s 사용 허락을 기다리는 중',
        'doing': {'read': '파일 읽는 중', 'edit': '파일 수정 중', 'run command': '명령 실행 중',
                  'search': '검색 중', 'tool': '도구 사용 중', 'verify': '검증 명령 실행 중'},
        'doing_other': '%s 사용 중', 'working': '작업 중', 'starting': '시작하는 중',
        'ended': {'failed': '오류로 멈춤', 'stopped': '실행이 끊김', 'cancelled': '취소됨',
                  'done': '작업 완료'},
        'more_files': '%s 외 %d개', 'left': '%d분 뒤 사라짐', 'more_rows': '… %d개 더',
        'empty': '표시할 작업이 없습니다', 'footer': '보기 전용 · Ctrl+C로 종료',
        'too_small': ('창이 작아 ID를 숨겼습니다', 'orche watch --once'),
    },
    'en': {
        'title': 'Orche-lite status', 'refresh': 'refreshes every %ds',
        'waiting': 'WAITING', 'running': 'RUNNING', 'failed': 'FAILED', 'done': 'DONE',
        'cancelled': 'CANCELED', 'stopped': 'STOPPED',
        'impl': 'impl', 'review': 'review', 'fix': 'fix', 'ask': 'ask', 'debate': 'debate',
        'child': 'lead', 'worker': 'worker', 'verify': 'verify',
        'permission': 'Waiting for your OK', 'input': 'Waiting for your answer',
        'allow': {'read': 'Waiting for your OK to read a file',
                  'edit': 'Waiting for your OK to edit a file',
                  'run command': 'Waiting for your OK to run a command',
                  'search': 'Waiting for your OK to search'},
        'allow_other': 'Waiting for your OK to use %s',
        'doing': {'read': 'Reading files', 'edit': 'Editing files', 'run command': 'Running a command',
                  'search': 'Searching', 'tool': 'Using a tool', 'verify': 'Running verification'},
        'doing_other': 'Using %s', 'working': 'Working', 'starting': 'Starting',
        'ended': {'failed': 'Stopped by an error', 'stopped': 'The run was cut off',
                  'cancelled': 'Canceled', 'done': 'Finished'},
        'more_files': '%s +%d more', 'left': 'gone in %dm', 'more_rows': '… %d more',
        'empty': 'No tasks to show', 'footer': 'View only · Ctrl+C to exit',
        'too_small': ('Too small to show IDs', 'orche watch --once'),
    },
}


def _phase(phase, words):
    name, _, count = phase.partition(' ')
    if name not in words:
        return ''
    return '(%s%s)' % (words[name], ' ' + count if count else '')


def _situation(row, words):
    """One plain-language line: what the worker is doing or waiting for."""
    status, action = _STATUS[row['label']], row['action']
    kind, _, base = action.partition(': ')
    if status == 'waiting':
        if action == 'needs input':
            text = words['input']
        elif kind == 'needs permission' and base:
            tool, _, base = base.partition(': ')
            text = words['allow'].get(tool) or (
                words['allow_other'] % tool if tool != 'tool' else words['permission'])
        else:
            text = words['permission']
    elif status == 'running':
        if kind:
            text = words['doing'].get(kind) or words['doing_other'] % kind
        else:
            text = words['starting' if row['label'] == 'starting' else 'working']
    else:
        text, base = words['ended'][status], ''
    parts = [text]
    if status in ('waiting', 'running'):
        if row['target']:
            parts.append(words['more_files'] % (row['target'], row['more']) if row['more']
                         else row['target'])
        elif base:
            parts.append(base)
    if row['minutes_left']:
        parts.append(words['left'] % row['minutes_left'])
    return parts


def render(rows, columns, height=None, lang='en', *, refresh=False, color=False):
    """Screen lines for a terminal of ``columns``; one column stays free."""
    words = _WORDS[lang]
    # One column spare, so a full line never wraps in Windows consoles.
    width, narrow = columns - 1, columns < NARROW_COLUMNS

    head = ['%s  %s' % (words['title'], datetime.datetime.now().strftime('%H:%M:%S'))]
    if refresh:
        note = words['refresh'] % REFRESH_SECONDS
        joined = head[0] + ' · ' + note
        head = [joined] if _width(joined) <= width else head + [note]
    statuses = [_STATUS[r['label']] for r in rows]
    counts = ''
    for key in ('waiting', 'running', 'failed', 'done', 'cancelled', 'stopped'):
        if key in ('cancelled', 'stopped') and key not in statuses:
            continue
        count = '%s %d' % (words[key], statuses.count(key))
        joined = counts + ' · ' + count if counts else count
        if counts and _width(joined) > width:  # wrap, never cut a count
            head.append(counts)
            joined = count
        counts = joined
    head.append(counts)

    branches = len({r['branch'] for r in rows}) > 1
    phases = [_phase(r['phase'], words) for r in rows]
    time_width = max([5] + [len(r['elapsed']) for r in rows])
    status_width = max(_width(words[key]) for key in _MARKS)
    model_width = max([11] + [min(20, _width(r['model'])) for r in rows])
    phase_width = max([0] + [_width(p) for p in phases])

    blocks = []
    for r, phase, status in zip(rows, phases, statuses):
        mark, tone = _MARKS[status]
        situation = _situation(r, words)
        if branches:
            situation.append(r['branch'])
        situation = '└ ' + ' · '.join(situation)
        worker = ['├ ID ' + r['worker']] if r.get('worker') else []
        if narrow:
            prefix = '%s  %s  %s  ' % (mark, r['elapsed'], words[status])
            room = width - _width(prefix) - (_width(phase) + 2 if phase else 0)
            first = prefix + _fit(r['model'], max(1, room)) + ('  ' + phase if phase else '')
            block = [first, '├ ' + r['title']] + worker + [situation]
        else:
            prefix = '%s  %s  %s  %s  ' % (mark, r['elapsed'].ljust(time_width),
                                           _fit(words[status], status_width, True),
                                           _fit(r['model'], model_width, True))
            first = prefix + (_fit(phase, phase_width, True) + '  ' if phase_width else '') + r['title']
            block = [first] + [' ' * _width(prefix) + line for line in worker + [situation]]
        block = [_fit(line, width).rstrip() for line in block]
        if color:
            block[0] = block[0].replace(mark, _paint(mark, tone), 1).replace(
                words[status], _paint(words[status], tone), 1)
            block[-1] = _paint(block[-1], 'dim')  # the situation line
        plain = len(block)  # lines before any approval ID
        if r.get('request_id'):
            # Approval needs the whole ID, so a long one wraps instead of being cut.
            for name in ('worker_id', 'attempt_id', 'request_id'):
                label, value = '  %s:' % name, _clean(r[name])
                if _width(label) + 1 + _width(value) <= width:
                    block.append(label + ' ' + value)
                    continue
                per = 2 if _width(value) != len(value) else 1  # columns per character
                first = max(0, (width - _width(label) - 1) // per)
                indent = '  ' if width >= 2 + per else ''
                step = max(1, (width - len(indent)) // per)
                block.append(_fit(label + ' ' + value[:first], width).rstrip())
                block.extend(indent + value[i:i + step] for i in range(first, len(value), step))
        blocks.append(block)
        if len(blocks) == 1:
            top_plain = plain

    head = [_fit(line, width).rstrip() for line in head]
    footer = [_fit(words['footer'], width)]
    if not blocks:
        return (head + [''] + [_fit(words['empty'], width)] + [''] + footer)[:height]
    lines = head + [line for block in blocks for line in [''] + block] + [''] + footer
    if height is None or len(lines) <= height:
        return lines
    # Too tall: drop the blank lines first, then whole tasks.
    body = [line for block in blocks for line in block]
    if len(head) + len(body) + len(footer) > height:
        body, shown = [], 0
        space = height - len(head) - len(footer) - 1
        for block in blocks:
            if len(body) + len(block) > space:
                break
            body.extend(block)
            shown += 1
        if shown or not rows[0].get('request_id'):
            body.append(_fit(words['more_rows'] % (len(blocks) - shown), width))
        else:
            # The approval on top must stay on screen: give up the other
            # lines, then its title, before its prompt or IDs.
            body = blocks[0]
            if narrow and len(body) > height:
                body, top_plain = body[:1] + body[2:], top_plain - 1
            if len(body) > height:
                # Never scroll the prompt away or show part of an ID.
                body = body[:top_plain] + [_fit(line, width).rstrip() for line in words['too_small']]
            if len(blocks) > 1 and len(body) < height:
                body = body + [_fit(words['more_rows'] % (len(blocks) - 1), width)]
            head = head[:max(0, height - len(body))]
            footer = footer[:max(0, height - len(head) - len(body))]
    return (head + body + footer)[:height]  # cut, never scroll


def _console():
    import ctypes
    from ctypes import wintypes
    kernel = ctypes.WinDLL('kernel32')
    kernel.GetStdHandle.restype = wintypes.HANDLE
    return ctypes, wintypes, kernel, wintypes.HANDLE(kernel.GetStdHandle(-11))


def _enable_ansi():
    if os.name != 'nt':
        return True
    ctypes, wintypes, kernel, handle = _console()
    mode = wintypes.DWORD()
    return bool(kernel.GetConsoleMode(handle, ctypes.byref(mode))
                and kernel.SetConsoleMode(handle, mode.value | 4))


def _clear_console():
    """Clear a Windows console without ANSI support, without running ``cls``."""
    ctypes, wintypes, kernel, handle = _console()

    class Info(ctypes.Structure):  # CONSOLE_SCREEN_BUFFER_INFO
        _fields_ = [('size', wintypes._COORD), ('cursor', wintypes._COORD),
                    ('attributes', wintypes.WORD), ('window', wintypes.SMALL_RECT),
                    ('maximum', wintypes._COORD)]

    info = Info()
    if not kernel.GetConsoleScreenBufferInfo(handle, ctypes.byref(info)):
        return
    origin, written = wintypes._COORD(0, 0), wintypes.DWORD()
    kernel.FillConsoleOutputCharacterW(handle, wintypes.WCHAR(' '),
                                       wintypes.DWORD(info.size.X * info.size.Y),
                                       origin, ctypes.byref(written))
    kernel.SetConsoleCursorPosition(handle, origin)


def watch(once=False, show_all=False, lang='en'):
    try:
        # Legacy console code pages cannot print every file name.
        if hasattr(sys.stdout, 'reconfigure'):
            sys.stdout.reconfigure(errors='replace')
        root = rt.runtime_root()
        started = datetime.datetime.now(datetime.timezone.utc)
        once = once or not sys.stdout.isatty()
        ansi = not once and _enable_ansi()
        color = _use_color(sys.stdout)
        symbols = _symbols(sys.stdout)
        if ansi:
            sys.stdout.write('\x1b[2J')
        while True:
            size = shutil.get_terminal_size((100, 24))
            rows = collect(root, started, datetime.datetime.now(datetime.timezone.utc),
                           show_all=show_all)
            lines = render(rows, size.columns or 100,
                           None if once else (size.lines or 24) - 1,
                           lang, refresh=not once, color=color)
            lines = [line.translate(symbols) for line in lines]
            if once:
                print('\n'.join(lines))
                return 0
            if ansi:
                sys.stdout.write('\x1b[H' + ''.join(l + '\x1b[K\n' for l in lines) + '\x1b[J')
            else:
                _clear_console()
                print('\n'.join(lines))
            sys.stdout.flush()
            time.sleep(REFRESH_SECONDS)
    except KeyboardInterrupt:
        return 0
