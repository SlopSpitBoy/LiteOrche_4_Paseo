"""Detached worker lifecycle, resumable batches and sequential reviewed runs."""

from contextlib import contextmanager
import datetime
import hashlib
import json
import os
from pathlib import Path
import re
import secrets
import shutil
import subprocess
import sys
import tempfile
import time

from . import runtime as rt
from .platform_compat import acquire_lock, atomic_write_json, is_locked
from .profiles import ProfileError, resolve_profile
from .providers import ClaudeAdapter, CodexAdapter, GeminiAdapter, PiAdapter
from .supervisor import cancel_worker, launch_detached_supervisor, wait_worker

try:
    from . import worktrees
except ImportError:
    worktrees = None


def _require_worktrees():
    global worktrees
    if worktrees is None:
        from . import worktrees as _worktrees
        worktrees = _worktrees
    return worktrees


ADAPTERS = {'claude': ClaudeAdapter, 'codex': CodexAdapter,
            'pi': PiAdapter, 'gemini': GeminiAdapter}
INPUT = (rt.WAITING_INPUT, rt.WAITING_PERMISSION, rt.RETRY_WITH_APPROVAL)


def lookup(worker_id, run_id=None):
    if not re.fullmatch(r'[A-Za-z0-9_-][A-Za-z0-9_.-]*', worker_id):
        raise ValueError('Invalid worker ID')
    if not run_id:
        matches = list((rt.runtime_root() / 'runs').glob('*/workers/' + worker_id + '/state.json'))
        if len(matches) != 1:
            raise ValueError('Unknown or ambiguous worker: ' + worker_id)
        run_id = matches[0].parents[2].name
    store = rt.WorkerStore(None, run_id, worker_id)
    if not store.state_path.exists():
        raise ValueError('Worker not found in run: ' + worker_id)
    return store


def config(store, attempt):
    return json.loads((store.worker_dir / ('launch-' + rt._component(attempt) + '.json')).read_text(encoding='utf-8'))


def prepare_launch(store, attempt, prompt, spec, session=None, retry_of=None, sandbox=None):
    cwd = str(Path(spec.get('cwd') or '.').resolve(strict=True))
    profile = resolve_profile(spec['provider'], project_dir=cwd)
    provider = profile['provider']
    if provider not in ADAPTERS:
        raise ProfileError('Unsupported provider: ' + str(provider))
    adapter = ADAPTERS[provider]()
    live = adapter.capabilities.supports_live_permission
    options = dict(model=profile.get('model'), live_permission=live,
                   effort=spec.get('thinking') or profile.get('effort') or profile.get('thinking'))
    mode = spec.get('mode')
    if provider == 'codex':
        options['sandbox'] = sandbox or mode or profile.get('sandbox')
    elif provider == 'gemini':
        options['approval_mode'] = mode or profile.get('approval_mode')
        options['sandbox'] = profile.get('sandbox')
    elif provider == 'pi':
        if not mode and (spec.get('cmd') == 'ask' or spec.get('kind') in ('ask', 'review')):
            mode = 'read-only'
        options['mode'] = mode
        options['thinking'] = options['effort']
    else:
        options['permission_mode'] = mode or profile.get('permission_mode')
    if not profile.get('allow_dangerous') and (options.get('sandbox') == 'danger-full-access'
                                               or options.get('approval_mode') == 'yolo'
                                               or options.get('permission_mode') == 'bypassPermissions'):
        raise ProfileError('Dangerous permission mode requires global opt-in')
    if session:
        if not adapter.capabilities.supports_resume:
            raise ProfileError('Provider does not support resume: ' + provider)
        cmd = adapter.build_resume_cmd(session, prompt, **options)
    else:
        cmd = adapter.build_launch_cmd(prompt, **options)
    exe = profile.get('executable') or cmd[0]
    cmd[0] = shutil.which(exe) or exe
    pos = len(cmd) - (provider == 'codex')
    extra_args = profile['args']
    if provider == 'pi' and '--no-mcp' in cmd:
        # Pi uses the last --tools value. Keep both restrictions after profile flags.
        if '--' in extra_args:
            raise ProfileError('Read-only pi profiles cannot end option parsing with --')
        pos = cmd.index('--no-mcp')
    cmd[pos:pos] = extra_args
    root = str(rt.runtime_root().resolve())
    return dict(run_id=store.run_id, worker_id=store.worker_id, attempt_id=attempt,
                store_root=root, usage_root=root, provider_name=provider, model=options['model'],
                adapter=type(adapter).__module__ + ':' + type(adapter).__name__, cmd=cmd,
                cwd=cwd, prompt=prompt,
                live_permission=live, retry_of=retry_of,
                spec=dict(provider=spec['provider'], cwd=cwd, mode=mode, thinking=spec.get('thinking'),
                          title=spec.get('title'), step_id=spec.get('step_id')))


@contextmanager
def _temp_env(env):
    overrides = {k: str(v) for k, v in (env or {}).items() if not k.upper().startswith('GIT_')}
    git_keys = {k for k in os.environ if k.upper().startswith('GIT_')}
    saved = {k: os.environ.get(k) for k in git_keys.union(overrides)}
    try:
        for key in git_keys:
            os.environ.pop(key, None)
        os.environ.update(overrides)
        yield
    finally:
        for k, v in saved.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v


def start(store, data, env=None):
    attempt = data['attempt_id']
    path = store.worker_dir / ('launch-' + attempt + '.json')
    if path.exists():
        raise ValueError('Attempt already dispatched')
    if env is not None:
        data['env'] = env
    # The previous supervisor may still be flushing its usage record.
    with acquire_lock(store.lock_path, blocking=True):
        atomic_write_json(path, data)
    script = str(Path(__file__).with_name('supervisor.py').resolve())
    with _temp_env(env):
        launch_detached_supervisor(sys.executable, script, path, store)
    if store.read_state().get('attempt_id') != attempt:
        raise ValueError('Supervisor failed to start: ' + store.worker_id)


def dispatch(run_id, spec, prompt, row, save, reuse=None, key='agent_id', phase=None, env=None):
    worker = reuse or 'w' + secrets.token_hex(12)
    store = rt.WorkerStore(None, run_id, worker)
    with acquire_lock(store.worker_dir / 'dispatch.lock'):
        session = None
        if reuse:
            state = store.read_state()
            session = state.get('session_id')
            if state.get('status') != rt.COMPLETED or not session or archived(store):
                raise ValueError('Reuse requires a completed session from this run')
            previous = config(store, state['attempt_id'])
            requested = spec
            spec, env = previous['spec'], previous.get('env')
            if requested.get('kind') == 'review' and previous['provider_name'] == 'pi':
                spec = dict(spec, kind='review', mode=requested.get('mode'))
        attempt = secrets.token_hex(12)
        data = prepare_launch(store, attempt, prompt, spec, session)
        if phase:
            row.update(phase=phase, labels={'orche_run': run_id, 'orche_step': spec['step_id']})
        row.update(worker_id=worker, attempt_id=attempt, status='launching', error='')
        row[key] = worker
        save()
        start(store, data, env=env)
        row['status'] = 'RUNNING'
        save()
    return worker


def send(worker, prompt):
    store = lookup(worker)
    dispatch(store.run_id, {}, prompt, {}, lambda: None, reuse=worker)


def recover(run_id, row):
    worker = row.get('worker_id') or row['agent_id']
    store = rt.WorkerStore(None, run_id, worker)
    if row.get('status') == 'launching':
        # The coordinator can exit between spawning and the first supervisor write.
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            state = store.read_state()
            if state and (not row.get('attempt_id') or state['attempt_id'] == row['attempt_id']):
                break
            time.sleep(.05)
    if not store.state_path.exists():
        raise ValueError('Missing worker state; refusing to repeat an uncertain launch')
    return store


def current(store, row):
    state = store.read_state()
    expected = row.get('attempt_id')
    actual = state.get('attempt_id')
    if expected and expected != actual:
        # Only explicitly approved retries may replace a saved attempt.
        cursor = actual
        seen = set()
        while cursor and cursor != expected and cursor not in seen:
            seen.add(cursor)
            cursor = config(store, cursor).get('retry_of')
        if cursor != expected:
            raise ValueError('Missing or unrelated worker attempt; refusing to relaunch')
        row['attempt_id'] = actual
    status = store.check_liveness()
    if status == rt.CRASHED:
        return dict(state, status=rt.CRASHED)
    return state


def request(store, state):
    attempt = state['attempt_id']
    if state['status'] == rt.WAITING_PERMISSION:
        for path in (store.control_dir / rt._component(attempt)).glob('perm-*.req.json'):
            record = json.loads(path.read_text(encoding='utf-8'))
            if not record['consumed'] and record['attempt_id'] == attempt:
                return record['req_id'], record['data']
        return '', {}
    for event in reversed(store.read_events()):
        if event.get('ts', '') < state.get('started_at', ''):
            break
        data = event.get('data') or {}
        if event['type'] == 'PERMISSION_DENIED':
            return data['req_id'], data['request']
        if data.get('permission_denials'):
            denial = data['permission_denials'][0]
            return str(denial.get('tool_use_id') or attempt), denial
        if event['type'] == 'PERMISSION_REQUEST':
            return str(data.get('request_id') or attempt), data
    return attempt, state.get('permission_request', {})


def permission_summary(store, state):
    req, data = request(store, state)
    track = 'live_permission' if state['status'] == rt.WAITING_PERMISSION else 'retry_with_approval'
    scope = data.get('approval_scope') or state.get('approval_scope', 'command')
    return (f"WAITING_INPUT {store.worker_id} {track} --attempt-id {state['attempt_id']} "
            f"--request-id {req} scope={scope} {json.dumps(data, ensure_ascii=False)}")


def approve(store, attempt, req, decision, sandbox=None):
    with acquire_lock(store.worker_dir / 'dispatch.lock'):
        state = current(store, {})
        if state['status'] not in INPUT or state['attempt_id'] != attempt:
            raise ValueError('No matching pending attempt')
        pending, data = request(store, state)
        if not pending or pending != req:
            raise ValueError('Permission request mismatch')
        live = state['status'] == rt.WAITING_PERMISSION
        previous = config(store, attempt)
        caps = ADAPTERS[previous['provider_name']]().capabilities
        if live and not caps.supports_live_permission:
            raise ValueError('Provider does not support live approval')
        if not live and not caps.supports_retry_approval:
            raise ValueError('Provider does not support retry approval')
        if live:
            store.write_permission_response(req, decision, attempt_id=attempt)
        else:
            session = state.get('session_id')
            if not session:
                raise ValueError('Cannot retry without a session')
            codex = previous['provider_name'] == 'codex'
            if decision == 'allow' and codex and not sandbox:
                raise ValueError('Specify --sandbox for this retry only')
            if sandbox and (not codex or decision != 'allow'):
                raise ValueError('Sandbox scope applies only to a Codex allow decision')
            prompt = ('Continue the previous task. Permission decision for this request only: '
                      + decision + '. Do not repeat denied actions. Request: ' + json.dumps(data))
            new = secrets.token_hex(12)
            launch = prepare_launch(store, new, prompt, previous['spec'], session, attempt, sandbox)
            # Reserve the decision before spawning; an interrupted retry is never replayed.
            with (store.control_dir / ('retry-' + attempt)).open('x', encoding='utf-8') as receipt:
                receipt.write(new)
            start(store, launch, env=previous.get('env'))
            if codex or decision != 'allow':
                return

    if live:
        deadline = time.monotonic() + 2
        while time.monotonic() < deadline:
            latest = store.read_state()
            if (latest['attempt_id'] != attempt or latest['status'] != rt.WAITING_PERMISSION
                    or request(store, latest)[0] not in ('', req)):
                break
            time.sleep(.05)
        return

    # Only the matching grant is eligible during this bounded wait.
    try:
        result = wait_worker(store, timeout=30)
    except TimeoutError:
        print(f'RUNNING: {store.worker_id} retry {new}; automatic approval window expired')
        return
    if result['status'] != rt.WAITING_PERMISSION or result['attempt_id'] != new:
        return
    with acquire_lock(store.worker_dir / 'dispatch.lock', blocking=True):
        latest = current(store, {})
        if latest['status'] != rt.WAITING_PERMISSION or latest['attempt_id'] != new:
            return
        rid, next_data = request(store, latest)
        if (rid and data.get('tool_name') and data['tool_name'] == next_data.get('tool_name')
                and data.get('tool_input') == next_data.get('tool_input')):
            store.write_permission_response(rid, 'allow', attempt_id=new)
        else:
            print(permission_summary(store, latest))


def extract_reply(agent_id, tail=60):
    store = lookup(agent_id)
    state = store.read_state()
    if state.get('last_message'):
        return state['last_message']
    for event in reversed(store.read_events(tail)):
        if event.get('ts', '') < state.get('started_at', ''):
            break
        if event['type'] == 'COMPLETED':
            return event['data'].get('result') or ''
    return ''


def archived(store):
    return (store.worker_dir / 'archived.json').exists()


def archive_quietly(agent_id):
    try:
        store = lookup(agent_id)
        with acquire_lock(store.worker_dir / 'dispatch.lock'):
            if store.read_state()['status'] != rt.COMPLETED:
                return False, 'worker not idle'
            atomic_write_json(store.worker_dir / 'archived.json', {'archived': True})
        return True, ''
    except (ValueError, OSError) as exc:
        return False, str(exc)


OUTPUT_LIMIT = 3072


def cap_output(text, limit=OUTPUT_LIMIT, log_path=None):
    data = text.encode("utf-8")
    if len(data) <= limit:
        return text
    if log_path is None:
        digest = hashlib.sha256(data).hexdigest()[:12]
        log_path = Path(tempfile.gettempdir()) / f"orche-output-{digest}.log"
    else:
        log_path = Path(log_path)
    try:
        if not log_path.exists() or log_path.read_bytes() != data:
            log_path.write_bytes(data)
    except OSError:
        pass
    notice = f"\n[truncated; full log: {log_path}]\n"
    budget = limit - len(notice.encode("utf-8"))
    if budget < 0:
        return notice.strip().encode("utf-8")[:limit].decode("utf-8", "ignore")
    return data[:budget].decode("utf-8", "ignore") + notice


STATUS_BY_KIND = {
    "impl": {"완료", "막힘", "done", "blocked"},
    "review": {"통과", "수정필요", "pass", "needs-fix"},
}
ID_LINE_RE = re.compile(r"(?i)^\s*-?\s*(?:ID|STEP_ID|\[STEP_ID)\s*:\s*(.*?)\s*$")
STATUS_LINE_RE = re.compile(r"(?i)^\s*-?\s*(?:상태|status)\s*:\s*(.*?)\s*$")
VERIFY_LINE_RE = re.compile(r"(?i)^\s*-?\s*(?:검증|verification|verify)\s*:\s*(.*?)\s*$")


def clean_lines(text):
    return [ln.replace("*", "").replace("`", "") for ln in text.splitlines()]


def matches_expected(text, step_id, kind=""):
    if not text:
        return False, "empty reply (no assistant message after last user message)"
    lines = clean_lines(text)

    def values(pattern):
        return [m.group(1).lower() for ln in lines if (m := pattern.match(ln))]

    ids = values(ID_LINE_RE)
    if not ids or any(i.removesuffix("]").strip() != step_id.lower() for i in ids):
        return False, f"missing or conflicting STEP_ID (expected '{step_id}')"
    allowed = STATUS_BY_KIND.get(kind) or STATUS_BY_KIND["impl"] | STATUS_BY_KIND["review"]
    statuses = values(STATUS_LINE_RE)
    if len(statuses) != 1:
        return False, "expected exactly one status line"
    status = statuses[0].rstrip(".").strip()
    if status not in allowed:
        return False, f"invalid status '{status}'"
    if kind == "impl":
        checks = values(VERIFY_LINE_RE)
        if len(checks) != 1:
            return False, "expected exactly one verification line"
        token = checks[0].removesuffix(".").strip()
        if token not in {"통과", "실패", "미실행", "pass", "fail", "skipped"}:
            return False, "invalid verification token"
        if status in ("완료", "done") and token not in ("통과", "pass"):
            return False, "status done requires passing verification"
    return True, ""


def cmd_reply(args):
    text = extract_reply(args.agent_id, args.tail)
    if args.expect:
        ok, reason = matches_expected(text, args.expect, args.kind)
        if not ok and args.tail < 60:
            text = extract_reply(args.agent_id, 60)
            ok, reason = matches_expected(text, args.expect, args.kind)
        if not ok:
            if text:
                print(text)
            sys.stderr.write(f"reply validation failed ({reason}).\n")
            sys.exit(2)
    print(text)


def git(*args, check=True):
    res = subprocess.run(
        ["git", "-c", "core.quotepath=false", *args], capture_output=True,
        env={k: v for k, v in os.environ.items() if not k.upper().startswith('GIT_')},
        encoding="utf-8", errors="replace"
    )
    if check and res.returncode != 0:
        sys.stderr.write(f"git {' '.join(args)} failed: {res.stderr.strip()}\n")
        sys.exit(1)
    return res


def in_git_repo():
    res = git("rev-parse", "--is-inside-work-tree", check=False)
    return res.returncode == 0 and res.stdout.strip() == "true"


def git_head():
    res = git("rev-parse", "--verify", "-q", "HEAD", check=False)
    return res.stdout.strip() if res.returncode == 0 else ""


def git_status_paths():
    out = git("status", "--porcelain", "-z", "-uall").stdout.split("\0")
    paths, i = set(), 0
    while i < len(out):
        entry = out[i]
        i += 1
        if len(entry) < 4:
            continue
        paths.add(os.path.normpath(entry[3:]))
        if entry[0] in "RC":  # -z rename/copy: next field is the source path
            if i < len(out) and out[i]:
                paths.add(os.path.normpath(out[i]))
            i += 1
    return paths


def path_state(root, rel):
    p = os.path.join(root, rel)
    if os.path.islink(p):
        return "SYMLINK:" + os.readlink(p)
    if os.path.isdir(p):
        return "DIR"
    if not os.path.exists(p):
        return "DELETED"
    h = hashlib.sha256()
    with open(p, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def git_root():
    return os.path.realpath(git("rev-parse", "--show-toplevel").stdout.strip())


def snapshot():
    if not in_git_repo():
        snap = {"git": False}
    else:
        root = git_root()
        snap = {
            "git": True,
            "head": git_head(),
            "files": {p: path_state(root, p) for p in sorted(git_status_paths())},
        }
    return snap


def cmd_snapshot(args):
    snap = snapshot()
    with open(args.snap_file, "w", encoding="utf-8") as f:
        json.dump(snap, f, ensure_ascii=False)


def committed_paths(old, new):
    if not new or old == new:
        return set()
    if not old:
        old = git("hash-object", "-t", "tree", os.devnull).stdout.strip()
    out = git("diff", "--name-only", "-z", "--no-renames", old, new).stdout
    return {os.path.normpath(p) for p in out.split("\0") if p}


def check_files(snap, allow, no_commit, require_change, saved_state=None):
    if not snap.get("git"):
        return [], 0, ""
    root = git_root()
    cwd = os.path.realpath(os.getcwd())
    allowed = {os.path.normpath(os.path.relpath(os.path.join(cwd, p), root)) for p in allow}
    before = snap.get("files", {})
    old, new = snap.get("head", ""), git_head()
    if no_commit and old != new:
        return [], 5, "UNEXPECTED_COMMIT"
    changed = committed_paths(old, new)
    for p in git_status_paths() | set(before):
        if path_state(root, p) != before.get(p):
            changed.add(p)
    if saved_state:
        path, content = saved_state
        if path.is_relative_to(root) and content is not None and path.read_bytes() == content.encode('utf-8'):
            changed.discard(str(path.relative_to(root)))
    changed = sorted(changed)
    unexpected = [p for p in changed if p not in allowed]
    if unexpected:
        return changed, 3, "UNEXPECTED: " + ", ".join(unexpected)
    if require_change and not allowed & set(changed):
        return changed, 4, "NO_ALLOWED_CHANGE"
    return changed, 0, ""


def cmd_check_files(args):
    with open(args.snapshot, encoding="utf-8") as f:
        snap = json.load(f)
    changed, rc, error = check_files(snap, args.allow, args.no_commit, args.require_change)
    if not snap.get("git"):
        print("CHANGED: skipped (non-git)")
    elif rc != 5:
        print("CHANGED:", ", ".join(changed) if changed else "none")
    if rc:
        sys.stderr.write(error + "\n")
        sys.exit(rc)


def safe_key(key):
    if re.fullmatch(r"[A-Za-z0-9_.-]{1,100}", key):
        return key
    return hashlib.sha256(key.encode()).hexdigest()


@contextmanager
def file_lock(key):
    path = Path(tempfile.gettempdir()) / f"orche-lock-{safe_key(key)}.lock"
    with acquire_lock(path, blocking=True):
        yield


def cmd_lock(args):
    if not args.command:
        sys.stderr.write("lock requires a command after --\n")
        sys.exit(2)
    cmd = args.command.copy()
    cmd[0] = shutil.which(cmd[0]) or cmd[0]
    with file_lock(args.key):
        rc = subprocess.run(cmd).returncode
    sys.exit(rc)


def atomic_write(path, text):
    f = tempfile.NamedTemporaryFile(dir=path.parent, delete=False)
    tmp = Path(f.name)
    try:
        with f:
            f.write(text.encode("utf-8"))
        os.replace(tmp, path)
    finally:
        tmp.unlink(missing_ok=True)


@contextmanager
def working_dir(path):
    previous = os.getcwd()
    os.chdir(path)
    try:
        yield
    finally:
        os.chdir(previous)


class Batch:
    def __init__(self, args):
        self.path = args.state.resolve()
        self.run_id = args.run_id
        raw = args.spec.read_bytes()
        digest = hashlib.sha256(raw).hexdigest()
        spec = json.loads(raw)
        self.saved = None
        if self.path.exists():
            self.saved = self.path.read_text(encoding="utf-8")
            self.state = json.loads(self.saved)
            if self.state.get("spec_sha256") != digest or self.state.get("run_id") != self.run_id:
                raise ValueError("state belongs to a different spec or run")
        else:
            self.state = dict(run_id=self.run_id, spec_sha256=digest,
                              started_at=datetime.datetime.now(datetime.timezone.utc).isoformat(),
                              batch_index=spec["batch_index"], cwd_snapshots={}, steps={})
        self.steps = self.state["steps"]
        self.config = {}
        self.groups = {}
        for s in spec["steps"]:
            if "depends_on" in s:
                raise ValueError("depends_on is not supported")
            sid = s["step_id"]
            if not sid or sid in self.config or s["kind"] not in STATUS_BY_KIND:
                raise ValueError("invalid kind or empty/duplicate step_id")
            impl = s["kind"] == "impl"
            s.setdefault("keep", impl)
            s.setdefault("require_change", impl)
            s.setdefault("no_commit", True)
            s.setdefault("allow", [])
            if not s["title"] or not s["provider"] or not isinstance(s["allow"], list):
                raise ValueError(f"invalid step: {sid}")
            s["brief_file"] = Path(s["brief_file"]).resolve()
            s["cwd"] = os.path.normcase(str(Path(s.get("cwd") or ".").resolve()))
            self.groups.setdefault(s["cwd"], []).append(sid)
            self.config[sid] = s
            self.steps.setdefault(sid, dict(status="pending", agent_id="", resumes=0,
                reply_summary="", reply_file="", changed=[], check_rc=None,
                archived=False, notified=False, error=""))
        if not self.config:
            raise ValueError("steps must not be empty")

    def save(self):
        data = json.dumps(self.state, ensure_ascii=False, indent=2)
        if data != self.saved:
            atomic_write(self.path, data)
            self.saved = data

    def dispatch(self):
        for sid, spec in self.config.items():
            row = self.steps[sid]
            if row['status'] != 'pending':
                row['agent_id'] = row.get('worker_id') or row['agent_id']
                continue
            cwd = spec['cwd']
            snapshots = self.state['cwd_snapshots']
            if cwd not in snapshots:
                with working_dir(cwd):
                    snapshots[cwd] = snapshot()
            dispatch(self.run_id, spec, spec['brief_file'].read_text(encoding='utf-8'),
                     row, self.save, spec.get('reuse_id'))

    def record_reply(self, sid, text):
        row = self.steps[sid]
        lines = text.splitlines()
        row["reply_summary"] = "\n".join(lines[:8])[:800]
        row["reply_file"] = ""
        if len(lines) > 8 or len(text) > 800:
            name = f"orche-{safe_key(self.run_id)}-{safe_key(sid)}.reply.txt"
            path = Path(tempfile.gettempdir()) / name
            atomic_write(path, text)
            row["reply_file"] = str(path)

    def observe(self, sid):
        row = self.steps[sid]
        store = recover(self.run_id, row)
        state = current(store, row)
        status = state['status']
        row.update(status='RUNNING', error='')
        if status in INPUT:
            row.update(status='NEEDS_INPUT', error=permission_summary(store, state))
        elif status == rt.COMPLETED:
            text = extract_reply(row["agent_id"], 60)
            self.record_reply(sid, text)
            ok, reason = matches_expected(text, sid, self.config[sid]["kind"])
            if ok:
                result = next(m[1] for line in clean_lines(text) if (m := STATUS_LINE_RE.match(line)))
                if result.lower().rstrip(".").strip() not in ("완료", "done", "통과", "pass"):
                    reason = result
            row.update(status="checking", error=reason)
        elif status in rt.TERMINAL_STATES:
            row.update(status='FAILED', error=status)

    def check_groups(self):
        for cwd, members in self.groups.items():
            rows = [self.steps[sid] for sid in members]
            waiting = [r for r in rows if r["check_rc"] is None]
            if not waiting:
                continue
            if any(r["status"] not in ("checking", "DONE", "FAILED") for r in rows):
                for row in waiting:
                    if row["status"] == "checking" and row["error"]:
                        row["status"] = "FAILED"
                continue
            specs = [self.config[sid] for sid in members]
            with working_dir(cwd):
                changed, rc, error = check_files(
                    self.state["cwd_snapshots"][cwd], [p for s in specs for p in s["allow"]],
                    any(s["no_commit"] for s in specs), any(s["require_change"] for s in specs),
                    saved_state=(self.path, self.saved))
            for row in waiting:
                row.update(changed=changed, check_rc=rc, error=error or row["error"])
                if row["status"] != "FAILED":
                    row["status"] = "FAILED" if row["error"] else "DONE"

    def summary(self, rc):
        self.save()
        lines = []
        for sid, row in self.steps.items():
            status = "RUNNING" if row["status"] == "checking" else row["status"]
            if status == "DONE":
                lines.append(f"{sid} {status} {row['agent_id']} {self.config[sid]['kind']}")
            else:
                lines.append(f"{sid} {status} {row['agent_id']} {row['error']}")
                if row["reply_summary"]:
                    lines.append(row["reply_summary"])
                if row["reply_file"]:
                    lines.append(f"REPLY: {row['reply_file']}")
        for cwd, members in self.groups.items():
            row = next((self.steps[s] for s in members if self.steps[s]["check_rc"] is not None), None)
            if row is not None:
                lines.append(
                    f"CHANGED: {cwd} {', '.join(row['changed']) or 'none'} rc: {row['check_rc']}"
                )
        if self.state["batch_index"] >= 3 and all(r["status"] in ("DONE", "FAILED") for r in self.steps.values()):
            lines.append("HANDOFF_RECOMMENDED: 3+ batches (or ~80k context); handoff at this boundary.")
        print(cap_output("\n".join(lines), OUTPUT_LIMIT,
                         self.path.with_name(self.path.name + ".log")))
        return rc

    def wait(self, timeout):
        deadline = time.monotonic() + timeout
        rows = self.steps.values()
        while True:
            for sid, row in self.steps.items():
                if row['status'] not in ('DONE', 'FAILED', 'checking'):
                    self.observe(sid)
                    if row['status'] == 'NEEDS_INPUT':
                        return self.summary(1)
            self.check_groups()
            for sid, row in self.steps.items():
                if row['status'] == 'DONE' and not self.config[sid]['keep'] and not row['archived']:
                    row['archived'], _ = archive_quietly(row['agent_id'])
            self.save()
            if any(r['status'] == 'FAILED' for r in rows):
                return self.summary(next((r['check_rc'] for r in rows if r['check_rc']), 1))
            if all(r['status'] == 'DONE' for r in rows):
                return self.summary(0)
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return self.summary(124)
            time.sleep(min(.15, remaining))


def cmd_run_batch(args):
    try:
        with file_lock("batch-" + hashlib.sha256(str(args.state.resolve()).encode()).hexdigest()):
            batch = Batch(args)
            try:
                batch.dispatch()
                rc = batch.wait(args.timeout)
            except TimeoutError as exc:
                print(f'run-batch: {exc}', file=sys.stderr)
                rc = batch.summary(124)
            except ProfileError as exc:
                print(f'run-batch: {exc}', file=sys.stderr)
                rc = batch.summary(2)
    except (OSError, ValueError, KeyError, TypeError) as exc:
        sys.stderr.write(f"run-batch: {exc}\n")
        sys.exit(2)
    sys.exit(rc)


class RunError(Exception):
    def __init__(self, message, code=1, status=None):
        super().__init__(message)
        self.code = code
        self.status = status


def run_verify(cmd, cwd, timeout=540):
    if isinstance(cmd, list):
        cmd = [shutil.which(cmd[0]) or cmd[0], *cmd[1:]]
    try:
        res = subprocess.run(
            cmd, cwd=str(cwd), shell=isinstance(cmd, str), timeout=timeout,
            capture_output=True, encoding="utf-8", errors="replace",
        )
    except subprocess.TimeoutExpired:
        return 124, f"verify_cmd timeout after {timeout}s"
    except OSError as exc:
        return 127, str(exc)
    out = ((res.stdout or "") + (res.stderr or "")).strip()
    return res.returncode, out


def is_test_path(path):
    parts = [p for p in re.split(r"[\\/]+", path.lower()) if p]
    if not parts:
        return False
    if any(p in {"test", "tests", "__tests__", "spec", "specs"} for p in parts):
        return True
    name = parts[-1]
    if name.startswith(("test_", "test.", "spec.")):
        return True
    return bool(re.search(r"[_.](?:test|spec)\.", name))


class Run:
    def __init__(self, plan_path, state_path, run_id=None):
        self.plan_path = Path(plan_path).resolve()
        self.state_path = Path(state_path).resolve()
        try:
            raw = self.plan_path.read_bytes()
        except OSError as exc:
            raise ValueError(f"cannot read plan: {exc}")
        self.plan_digest = hashlib.sha256(raw).hexdigest()
        try:
            plan = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise ValueError(f"invalid plan JSON: {exc}")
        if not isinstance(plan, dict):
            raise ValueError("plan must be a JSON object")
        cwd = plan.get("cwd")
        if not isinstance(cwd, str) or not cwd.strip():
            raise ValueError("plan requires cwd")
        self.cwd = Path(cwd).resolve()
        steps = plan.get("steps")
        if not isinstance(steps, list) or not steps:
            raise ValueError("plan requires non-empty steps[]")
        self.steps = []
        seen = set()
        for index, raw_step in enumerate(steps):
            if not isinstance(raw_step, dict):
                raise ValueError(f"step {index} must be an object")
            if "depends_on" in raw_step:
                raise ValueError("depends_on is not supported")
            sid = raw_step.get("step_id")
            if not isinstance(sid, str) or not sid.strip() or sid in seen:
                raise ValueError(f"invalid or duplicate step_id at index {index}")
            seen.add(sid)
            step = dict(raw_step)
            if not isinstance(step.get("title"), str) or not step["title"].strip():
                raise ValueError(f"step {sid}: invalid title")
            if not isinstance(step.get("provider"), str) or not step["provider"].strip():
                raise ValueError(f"step {sid}: invalid provider")
            if not isinstance(step.get("brief"), str) or not step["brief"].strip():
                raise ValueError(f"step {sid}: invalid brief")
            allow = step.get("allow")
            if not isinstance(allow, list) or not all(isinstance(p, str) and p for p in allow):
                raise ValueError(f"step {sid}: allow must be a list of paths")
            if "require_change" in step:
                if not isinstance(step["require_change"], bool):
                    raise ValueError(f"step {sid}: require_change must be boolean")
            else:
                step["require_change"] = bool(allow)
            step["review"] = bool(step.get("review", False))
            if step["review"] and (
                not isinstance(step.get("review_provider"), str)
                or not step["review_provider"].strip()
            ):
                raise ValueError(f"step {sid}: review_provider required when review is true")
            step["checkpoint"] = bool(step.get("checkpoint", False))
            if "no_commit" in step:
                if not isinstance(step["no_commit"], bool):
                    raise ValueError(f"step {sid}: no_commit must be boolean")
            else:
                step["no_commit"] = True
            for key in ("thinking", "mode"):
                if step.get(key) is not None and not isinstance(step[key], str):
                    raise ValueError(f"step {sid}: {key} must be a string")
            timeout = step.get("timeout", 540)
            if not isinstance(timeout, int) or isinstance(timeout, bool) or timeout <= 0:
                raise ValueError(f"step {sid}: timeout must be a positive integer")
            step["timeout"] = timeout
            verify = step.get("verify_cmd")
            if verify is not None:
                if isinstance(verify, str):
                    if not verify.strip():
                        raise ValueError(f"step {sid}: verify_cmd must not be empty")
                elif isinstance(verify, list) and verify and all(
                    isinstance(x, str) and x for x in verify
                ):
                    pass
                else:
                    raise ValueError(f"step {sid}: verify_cmd must be a string or list")
            step["verify_cmd"] = verify
            self.steps.append(step)

        if self.state_path.exists():
            try:
                self.state = json.loads(self.state_path.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError) as exc:
                raise ValueError(f"invalid state: {exc}")
            if self.state.get("plan_sha256") != self.plan_digest:
                raise ValueError("state belongs to a different plan")
            if run_id and self.state.get("run_id") != run_id:
                raise ValueError("state belongs to a different run")
            if not isinstance(self.state.get("steps"), dict):
                raise ValueError("invalid state steps")
            self.run_id = self.state.get("run_id") or run_id
            if not self.run_id:
                raise ValueError("state has no run_id")
            self.state["run_id"] = self.run_id
            for step in self.steps:
                self.state["steps"].setdefault(step["step_id"], self._new_row())
            for row in self.state["steps"].values():
                for key, value in self._new_row().items():
                    row.setdefault(key, value)
            self.state.setdefault("snapshots", {})
            self.state.setdefault("fix_snapshots", {})
            self.state.setdefault("review_snapshots", {})
            self.state.setdefault("notified", False)
            self.state.setdefault("notify_error", "")
        else:
            self.run_id = run_id or f"r{datetime.datetime.now():%Y%m%d%H%M%S}-{secrets.token_hex(2)}"
            self.state = {
                "run_id": self.run_id,
                "plan_sha256": self.plan_digest,
                "started_at": datetime.datetime.now(datetime.timezone.utc).isoformat(),
                "snapshots": {},
                "fix_snapshots": {},
                "review_snapshots": {},
                "steps": {step["step_id"]: self._new_row() for step in self.steps},
                "notified": False,
                "notify_error": "",
                "finished": False,
                "stop_reason": "",
            }
        self._saved_state_hash = None

    @staticmethod
    def _new_row():
        return {
            "status": "pending", "phase": "impl", "agent_id": "", "labels": {},
            "changed": [], "fix_changed": [], "tests_changed": [], "check_rc": None, "verify_rc": None,
            "review_status": "", "review_agent_id": "", "review_done": False,
            "review_reply": "", "fix_agent_id": "", "fix_done": False,
            "rereview_agent_id": "", "rereview_done": False, "rereview_reply": "",
            "archived": False, "error": "",
        }

    def save(self):
        data = json.dumps(self.state, ensure_ascii=False, indent=2)
        atomic_write(self.state_path, data)
        self._saved_state_hash = hashlib.sha256(data.encode("utf-8")).hexdigest()

    def dry_run(self):
        lines = ["STEP | PROFILE | VERIFY | REVIEW | CHECKPOINT"]
        for step in self.steps:
            verify = step.get("verify_cmd")
            if isinstance(verify, list):
                verify = " ".join(verify)
            profile = step["provider"]
            if step.get("thinking"):
                profile += f" ({step['thinking']})"
            lines.append(" | ".join([
                step["step_id"],
                profile,
                verify or "-",
                f"yes ({step['review_provider']})" if step["review"] else "no",
                "yes" if step["checkpoint"] else "no",
            ]))
        print(cap_output("\n".join(lines), OUTPUT_LIMIT))

    def write_brief(self, tag, brief, kind="impl"):
        text = brief.strip()
        if "[STEP_ID:" not in text:
            text = f"[STEP_ID: {tag}]\n{text}"
        if kind == "impl" and not (
                "Verification: pass | fail | skipped" in text or "검증: 통과" in text):
            text += (
                f"\n\nReply in <= 8 lines using exactly one ID and one status line:\n"
                f"ID: {tag}\nStatus: done | blocked\nChanged: <files>\n"
                "Verification: pass | fail | skipped\nChecks: <one line>\nNotes: <blocker or none>"
            )
        elif kind == "review" and not (
                "Status: pass | needs-fix" in text or "상태: 통과 | 수정필요" in text):
            text += (
                f"\n\nReply in <= 8 lines:\nID: {tag}\nStatus: pass | needs-fix\n"
                "Findings: <critical bugs/regressions only, max 5, 1 line each>"
            )
        path = (
            Path(tempfile.gettempdir())
            / f"orche-{safe_key(self.run_id)}-{safe_key(tag)}.brief.txt"
        )
        atomic_write(path, text + "\n")
        return path

    def start_worker_phase(self, step, row, phase, tag, title, provider, brief, kind,
                           mode=None, thinking=None, reuse=None):
        spec = dict(step_id=tag, title=title, provider=provider, cwd=str(self.cwd), kind=kind,
                    mode=mode, thinking=thinking)
        prompt = self.write_brief(tag, brief, kind).read_text(encoding='utf-8')
        key = 'agent_id' if phase == 'impl' else phase + '_agent_id'
        return dispatch(self.run_id, spec, prompt, row, self.save, reuse, key, phase)

    def review_brief(self, step, row, prior_findings=""):
        sid = step["step_id"]
        head = self.state["snapshots"].get(sid, {}).get("head") or ""
        lines = [
            "Read-only review. Do NOT edit, create, or delete any files.",
            f"Review the implementation of step {sid}.",
            "",
            f"Original brief:\n{step['brief'].strip()}",
            "",
            f"Changed files: {', '.join(row['changed']) or 'none'}",
        ]
        if prior_findings:
            lines.extend([
                "",
                "Previous review findings (verify resolved and check for new regressions):",
                prior_findings.strip(),
            ])
        if head:
            lines.append(f"Base commit (HEAD): {head}")
        reviewer = resolve_profile(step['review_provider'], project_dir=str(self.cwd))
        if reviewer['provider'] == 'pi':
            lines.append('Read the changed files directly. Shell commands are unavailable.')
        else:
            lines.append(
                f"For tracked files run scoped `git diff {head or '<base>'} -- <files>`; "
                "read untracked files directly."
            )
        return "\n".join(lines)

    def wait_worker(self, row, tag, timeout):
        store = recover(self.run_id, row)
        state = current(store, row)
        if state['status'] not in rt.TERMINAL_STATES and state['status'] not in INPUT:
            try:
                wait_worker(store, timeout)
            except TimeoutError:
                raise RunError(f'{tag} timeout after {timeout}s', code=124)
            state = current(store, row)
        self.save()
        if state['status'] in INPUT:
            raise RunError(permission_summary(store, state), status='NEEDS_INPUT')
        if state['status'] != rt.COMPLETED:
            raise RunError(f"{tag} worker status: {state['status']}")

    def run_review(self, step, row):
        sid = step["step_id"]
        rev_id = f"{sid}-rev1"
        if row.get("review_done"):
            return row.get("review_reply", ""), row.get("review_status") == "needs-fix"
        agent_id = row['review_agent_id']
        self.wait_worker(row, rev_id, step['timeout'])
        reply = extract_reply(agent_id, 60)
        ok, reason = matches_expected(reply, rev_id, "review")
        if not ok:
            raise RunError(f"{sid} invalid review reply: {reason}")
        status_line = next(
            (m[1] for line in clean_lines(reply) if (m := STATUS_LINE_RE.match(line))), "")
        token = status_line.lower().rstrip(".").strip()
        if token in ("pass", "통과"):
            row.update(review_status="pass", review_reply=reply, review_done=True)
            self.save()
            archive_quietly(agent_id)
        elif token in ("needs-fix", "수정필요"):
            row.update(review_status="needs-fix", review_reply=reply, review_done=True)
            self.save()
        else:
            raise RunError(f"{sid} review status: {status_line.strip()}")
        return reply, row["review_status"] == "needs-fix"

    def rereview_brief(self, step, row):
        sid = step["step_id"]
        head = self.state["snapshots"].get(sid, {}).get("head") or ""
        fix_changed = row.get("fix_changed") or []
        lines = [
            "Read-only re-review in the same session. Do NOT edit, create, or delete any files.",
            f"The implementer fixed your previous findings for step {sid}.",
        ]
        if fix_changed:
            lines.append(f"Fix-changed files (inspect first): {', '.join(fix_changed)}")
        lines.append(f"All changed files: {', '.join(row['changed']) or 'none'}")
        lines.append(
            "Inspect the updated hunks/files and their direct callers to verify your prior findings "
            "AND check for any new regressions (do not re-read unrelated unchanged parts of the codebase)."
        )
        if head:
            lines.append(f"Base commit (HEAD): {head}")
        return "\n".join(lines)

    def start_rereview(self, step, row, fresh=False):
        sid = step['step_id']
        prev = row.get('review_agent_id')
        reuse = None
        if prev and not fresh:
            try:
                store = lookup(prev, self.run_id)
                state = store.read_state()
                if state.get('session_id') and state['status'] == rt.COMPLETED and not archived(store):
                    reuse = prev
            except (ValueError, OSError):
                pass
        brief = (self.rereview_brief(step, row) if reuse else
                 self.review_brief(step, row, prior_findings=row['review_reply']))
        self.start_worker_phase(step, row, 'rereview', sid + '-rev2', f'[Orche] re-review {sid}',
                                step['review_provider'], brief, 'review', reuse=reuse)

    def run_rereview(self, step, row):
        sid = step['step_id']
        rev2_id = sid + '-rev2'
        if row.get('rereview_done'):
            return row['rereview_reply'], row['review_status'] == 'needs-fix'
        agent_id = row['rereview_agent_id']
        try:
            self.wait_worker(row, rev2_id, step['timeout'])
        except RunError as exc:
            if (exc.status or exc.code == 124 or agent_id != row['review_agent_id']
                    or lookup(agent_id).read_state()['status'] != rt.FAILED):
                raise
            self.check_review_files(step, row)
            self.start_rereview(step, row, fresh=True)
            return self.run_rereview(step, row)
        reply = extract_reply(agent_id)
        ok, reason = matches_expected(reply, rev2_id, "review")
        if not ok:
            raise RunError(f"{sid} invalid re-review reply: {reason}")
        status_line = next(
            (m[1] for line in clean_lines(reply) if (m := STATUS_LINE_RE.match(line))), "")
        token = status_line.lower().rstrip(".").strip()
        if token in ("pass", "통과"):
            row.update(review_status="pass", rereview_reply=reply, rereview_done=True)
        elif token in ("needs-fix", "수정필요"):
            row.update(review_status="needs-fix", rereview_reply=reply, rereview_done=True)
        else:
            raise RunError(f"{sid} re-review status: {status_line.strip()}")
        self.save()
        archive_quietly(agent_id)
        return reply, row["review_status"] == "needs-fix"

    def fix_brief(self, step, review_reply):
        return (
            step["brief"].strip()
            + "\n\nReview findings (needs-fix):\n"
            + review_reply.strip()
            + "\n\nAddress the review findings above. Edit only allowed paths: "
            + ", ".join(step["allow"])
        )

    def run_fix(self, step, row):
        sid = step["step_id"]
        fix_id = f"{sid}-fix1"
        if row.get("fix_done"):
            return
        agent_id = row['fix_agent_id']
        self.wait_worker(row, fix_id, step['timeout'])
        reply = extract_reply(agent_id, 60)
        ok, reason = matches_expected(reply, fix_id, "impl")
        if not ok:
            raise RunError(f"{sid} invalid fix reply: {reason}")
        status_line = next(
            (m[1] for line in clean_lines(reply) if (m := STATUS_LINE_RE.match(line))), "")
        if status_line.lower().rstrip(".").strip() not in ("완료", "done"):
            raise RunError(f"{sid} fix status: {status_line.strip()}")
        self.check_fix_files(step, row)
        self.verify_step(step, row)
        self.check_fix_files(step, row)
        row["fix_done"] = True
        self.save()
        archive_quietly(agent_id)

    def _cwd_git_root(self):
        res = git("-C", str(self.cwd), "rev-parse", "--show-toplevel", check=False)
        if res.returncode != 0 or not res.stdout.strip():
            return None
        return os.path.realpath(res.stdout.strip())

    def _state_rel_path(self, root=None):
        root = root or self._cwd_git_root()
        if not root:
            return None
        rel = os.path.normpath(os.path.relpath(
            os.path.realpath(self.state_path), root))
        if rel == os.pardir or rel.startswith(os.pardir + os.sep) or os.path.isabs(rel):
            return None
        return rel

    def _state_matches_saved(self):
        if self._saved_state_hash is None:
            return False
        try:
            data = self.state_path.read_bytes()
        except OSError:
            return False
        return hashlib.sha256(data).hexdigest() == self._saved_state_hash

    def _filter_saved_state(self, changed, check_rc, error, allow, require_change):
        if not check_rc or check_rc == 5 or not changed:
            return changed, check_rc, error
        if not any(os.path.basename(p) == self.state_path.name for p in changed):
            return changed, check_rc, error
        if not self._state_matches_saved():
            return changed, check_rc, error
        root = self._cwd_git_root()
        rel_state = self._state_rel_path(root)
        if not rel_state or rel_state not in changed:
            return changed, check_rc, error
        changed = [p for p in changed if p != rel_state]
        cwd = os.path.realpath(self.cwd)
        allowed = {os.path.normpath(os.path.relpath(os.path.join(cwd, p), root))
                   for p in allow}
        unexpected = [p for p in changed if p not in allowed]
        if unexpected:
            return changed, 3, "UNEXPECTED: " + ", ".join(unexpected)
        if require_change and not allowed & set(changed):
            return changed, 4, "NO_ALLOWED_CHANGE"
        return changed, 0, ""

    def check_review_files(self, step, row):
        sid = step["step_id"]
        review_snap = self.state["review_snapshots"][sid]
        with working_dir(str(self.cwd)):
            changed, check_rc, error = check_files(
                review_snap, [], step["no_commit"], False)
            changed, check_rc, error = self._filter_saved_state(
                changed, check_rc, error, [], False)
        if check_rc != 0:
            raise RunError(f"{sid} review file check failed (rc {check_rc}): {error}", code=check_rc)
        return changed, check_rc, error

    def check_step_files(self, step, row):
        sid = step["step_id"]
        with working_dir(str(self.cwd)):
            changed, check_rc, error = check_files(
                self.state["snapshots"][sid], step["allow"], step["no_commit"],
                step["require_change"])
            changed, check_rc, error = self._filter_saved_state(
                changed, check_rc, error, step["allow"], step["require_change"])
        tests_changed = sorted(
            set(row.get("tests_changed", []))
            | {p for p in changed if is_test_path(p)})
        row.update(changed=changed, tests_changed=tests_changed, check_rc=check_rc)
        self.save()
        if check_rc != 0:
            raise RunError(f"{sid} file check failed (rc {check_rc}): {error}", code=check_rc)

    def check_fix_files(self, step, row):
        sid = step["step_id"]
        fix_snap = self.state.get("fix_snapshots", {}).get(sid)
        if fix_snap is None:
            raise RunError(f"{sid} missing fix snapshot")
        with working_dir(str(self.cwd)):
            fix_changed, fix_rc, fix_error = check_files(
                fix_snap, step["allow"], step["no_commit"], step["require_change"])
            fix_changed, fix_rc, fix_error = self._filter_saved_state(
                fix_changed, fix_rc, fix_error, step["allow"], step["require_change"])
            all_changed, all_rc, all_error = check_files(
                self.state["snapshots"][sid], step["allow"], step["no_commit"], False)
            all_changed, all_rc, all_error = self._filter_saved_state(
                all_changed, all_rc, all_error, step["allow"], False)
        tests_changed = sorted(
            set(row.get("tests_changed", []))
            | {p for p in list(all_changed) + list(fix_changed) if is_test_path(p)})
        check_rc = fix_rc or all_rc
        error = fix_error or all_error
        row.update(
            changed=all_changed, fix_changed=fix_changed,
            tests_changed=tests_changed, check_rc=check_rc,
        )
        self.save()
        if check_rc != 0:
            raise RunError(f"{sid} file check failed (rc {check_rc}): {error}", code=check_rc)

    def verify_step(self, step, row):
        sid = step["step_id"]
        if step["verify_cmd"] is None:
            return
        rc, output = run_verify(step["verify_cmd"], self.cwd, step["timeout"])
        row["verify_rc"] = rc
        self.save()
        if rc != 0:
            raise RunError(
                f"{sid} verify_cmd failed (rc {rc}): {output[:200]}",
                code=124 if rc == 124 else 1)

    def finish_step(self, step, row):
        row["phase"] = "done"
        row["status"] = "DONE"
        self.save()
        if row["agent_id"]:
            ok, error = archive_quietly(row["agent_id"])
            row["archived"] = ok
            if not ok:
                row["archive_error"] = error
            self.save()

    def run_step(self, step, row):
        sid = step["step_id"]
        if row["status"] == "DONE":
            return
        if row["status"] == "FAILED":
            raise RunError(f"step previously failed; refusing to relaunch {sid}")
        if row["status"] not in ("pending", "launching", "RUNNING", "NEEDS_INPUT"):
            raise RunError(f"unexpected step state for {sid}: {row['status']}")
        if row["status"] == "NEEDS_INPUT":
            row.update(status="RUNNING", error="")
            self.save()
        if sid not in self.state["snapshots"]:
            with working_dir(str(self.cwd)):
                self.state["snapshots"][sid] = snapshot()
            self.save()
        if row.get("phase", "impl") == "impl":
            if row['status'] == 'pending':
                self.start_worker_phase(step, row, 'impl', sid, step['title'], step['provider'],
                                        step['brief'], 'impl', step.get('mode'), step.get('thinking'))
            row['agent_id'] = row.get('worker_id') or row['agent_id']
            self.wait_worker(row, sid, step['timeout'])
            reply = extract_reply(row["agent_id"], 60)
            ok, reason = matches_expected(reply, sid, "impl")
            if not ok:
                raise RunError(f"{sid} invalid worker reply: {reason}")
            status_line = next(
                (m[1] for line in clean_lines(reply) if (m := STATUS_LINE_RE.match(line))), "")
            if status_line.lower().rstrip(".").strip() not in ("완료", "done"):
                raise RunError(f"{sid} worker status: {status_line.strip()}")
            self.check_step_files(step, row)
            self.verify_step(step, row)
            self.check_step_files(step, row)
            if step["review"]:
                rev_id = f"{sid}-rev1"
                with working_dir(str(self.cwd)):
                    self.state["review_snapshots"][sid] = snapshot()
                self.save()
                self.start_worker_phase(
                    step, row, "review", rev_id, f"[Orche] review {sid}",
                    step["review_provider"], self.review_brief(step, row), "review")
            else:
                self.finish_step(step, row)
                return
        if row.get("phase") == "review":
            if sid not in self.state["review_snapshots"]:
                with working_dir(str(self.cwd)):
                    self.state["review_snapshots"][sid] = snapshot()
                self.save()
            review_reply, needs_fix = self.run_review(step, row)
            self.check_review_files(step, row)
            self.check_step_files(step, row)
            if not needs_fix:
                self.finish_step(step, row)
                return
            if sid not in self.state["fix_snapshots"]:
                with working_dir(str(self.cwd)):
                    self.state["fix_snapshots"][sid] = snapshot()
                self.save()
            fix_id = f"{sid}-fix1"
            self.start_worker_phase(
                step, row, "fix", fix_id, f"[Orche] fix {sid}",
                step["provider"], self.fix_brief(step, review_reply), "impl",
                mode=step.get("mode"), thinking=step.get("thinking"))
        if row.get("phase") == "fix":
            self.run_fix(step, row)
            with working_dir(str(self.cwd)):
                self.state["review_snapshots"][sid] = snapshot()
            self.save()
            self.start_rereview(step, row)
        if row.get("phase") == "rereview":
            if sid not in self.state["review_snapshots"]:
                with working_dir(str(self.cwd)):
                    self.state["review_snapshots"][sid] = snapshot()
                self.save()
            reply, needs_fix = self.run_rereview(step, row)
            self.check_review_files(step, row)
            self.check_step_files(step, row)
            if needs_fix:
                detail = "\n".join(reply.splitlines()[:8])[:800].strip()
                msg = f"{sid} re-review still needs-fix"
                raise RunError(f"{msg}\n{detail}" if detail else msg)
            self.finish_step(step, row)

    def step_report(self, sid, row):
        out = [f"{sid} DONE"]
        out.append("CHANGED: " + (", ".join(row["changed"]) or "none"))
        if row["tests_changed"]:
            out.append("TESTS_CHANGED: " + ", ".join(row["tests_changed"]))
        if row["verify_rc"] is not None:
            out.append("VERIFY: " + ("pass" if row["verify_rc"] == 0 else "fail"))
        if row.get("review_status"):
            rev = row["review_status"]
            if row.get("rereview_done"):
                mode = (
                    "reused"
                    if row.get("rereview_agent_id") == row.get("review_agent_id")
                    else "fresh"
                )
                rev += f" (after fix, {mode})"
            out.append("REVIEW: " + rev)
        return out

    def notify(self, agent_id, summary, reason):
        if self.state.get("notified"):
            return
        self.state["notified"] = True
        self.state["notify_error"] = ""
        self.save()
        text = f"[Orche run {self.run_id}] {reason}\n{summary}"
        try:
            send(agent_id, text)
        except (ValueError, OSError, ProfileError) as exc:
            self.state['notify_error'] = str(exc)
            self.save()

    def execute(self, notify_agent=None):
        if self.state.get("stop_reason") in ("checkpoint", "timeout", "needs_input"):
            self.state["notified"] = False
        lines = []
        rc = 0
        stop_reason = "completed"
        checkpoint_hit = ""
        for step in self.steps:
            sid = step["step_id"]
            row = self.state["steps"][sid]
            if row["status"] == "DONE":
                lines.append(f"{sid} DONE (already)")
                continue
            try:
                self.run_step(step, row)
            except RunError as exc:
                if exc.status == "NEEDS_INPUT":
                    row["status"] = "NEEDS_INPUT"
                    stop_reason = "needs_input"
                    lines.append(f"{sid} NEEDS_INPUT: {exc}")
                elif exc.code == 124:
                    stop_reason = "timeout"
                    lines.append(f"{sid} FAILED: {exc}")
                else:
                    row["status"] = "FAILED"
                    stop_reason = "failed"
                    lines.append(f"{sid} FAILED: {exc}")
                    if row.get("review_agent_id") and row.get("review_done") and not row.get("rereview_done"):
                        archive_quietly(row["review_agent_id"])
                row["error"] = str(exc)[:300]
                self.save()
                rc = exc.code
                break
            except (TimeoutError, ProfileError) as exc:
                # Preserve the last recoverable phase, including an uncertain launch.
                rc = 124 if isinstance(exc, TimeoutError) else 1
                stop_reason = 'timeout' if rc == 124 else 'failed'
                row['error'] = str(exc)[:300]
                lines.append(f"{sid} {row['status']}: {exc}")
                break
            except (OSError, ValueError, KeyError, TypeError) as exc:
                row["status"] = "FAILED"
                row["error"] = str(exc)[:300]
                self.save()
                if row.get("review_agent_id") and row.get("review_done") and not row.get("rereview_done"):
                    archive_quietly(row["review_agent_id"])
                lines.append(f"{sid} FAILED: {exc}")
                rc = 1
                stop_reason = "failed"
                break
            lines.extend(self.step_report(sid, row))
            if step["checkpoint"]:
                checkpoint_hit = sid
                stop_reason = "checkpoint"
                break
        all_done = all(
            self.state["steps"][step["step_id"]]["status"] == "DONE"
            for step in self.steps
        )
        done_count = sum(
            1 for step in self.steps
            if self.state["steps"][step["step_id"]]["status"] == "DONE"
        )
        self.state["finished"] = bool(all_done and rc == 0)
        self.state["stop_reason"] = stop_reason
        self.save()
        lines.append(
            f"RUN: {self.run_id} | {stop_reason} | steps: {done_count}/{len(self.steps)}"
        )
        if checkpoint_hit:
            lines.append(f"CHECKPOINT: {checkpoint_hit}")
        if all_done and rc == 0:
            lines.append("ALL_DONE")
        output = cap_output(
            "\n".join(lines), OUTPUT_LIMIT,
            self.state_path.with_name(self.state_path.name + ".log"))
        if notify_agent:
            self.notify(notify_agent, output, stop_reason)
        print(output)
        return rc


def cmd_run(args):
    try:
        if args.dry_run:
            Run(args.plan, args.state, args.run_id).dry_run()
            return
        lock_key = "run-" + hashlib.sha256(str(args.state.resolve()).encode()).hexdigest()
        with file_lock(lock_key):
            run = Run(args.plan, args.state, args.run_id)
            rc = run.execute(args.notify_agent)
    except (OSError, ValueError, KeyError, TypeError, ProfileError) as exc:
        sys.stderr.write(f"run: {exc}\n")
        sys.exit(2)
    sys.exit(rc)


class ParallelRun:
    def __init__(self, plan_path, state_path, run_id=None, max_parallel=None, timeout=None):
        self.plan_path = Path(plan_path).resolve()
        self.state_path = Path(state_path).resolve()
        try:
            raw = self.plan_path.read_bytes()
        except OSError as exc:
            raise RunError(f"cannot read plan: {exc}", code=2)
        self.plan_digest = hashlib.sha256(raw).hexdigest()
        try:
            plan = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise RunError(f"invalid plan JSON: {exc}", code=2)
        if not isinstance(plan, dict):
            raise RunError("plan must be a JSON object", code=2)

        cwd = plan.get("cwd")
        if not isinstance(cwd, str) or not cwd.strip():
            raise RunError("plan requires cwd", code=2)
        self.cwd = Path(cwd).resolve()
        if not self.cwd.is_dir():
            raise RunError(f"cwd does not exist: {self.cwd}", code=2)
        with working_dir(str(self.cwd)):
            if not in_git_repo():
                raise RunError("run-parallel requires a Git repository", code=2)
            self.repo_root = Path(git_root())

        default_mp = worktrees.DEFAULT_MAX_PARALLEL if worktrees is not None else 3
        mp = max_parallel if max_parallel is not None else plan.get("max_parallel", default_mp)
        if not isinstance(mp, int) or isinstance(mp, bool) or mp < 1:
            raise RunError("max_parallel must be an integer >= 1", code=2)
        self.max_parallel = mp

        self.branch_prefix = plan.get("branch_prefix") or "liteorche"
        if not isinstance(self.branch_prefix, str) or not self.branch_prefix.strip():
            raise RunError("branch_prefix must be a non-empty string", code=2)
        wt_root = plan.get("worktree_root")
        self.worktree_root = Path(wt_root).resolve() if wt_root else None

        self.default_timeout = timeout
        if timeout is not None and (not isinstance(timeout, int) or isinstance(timeout, bool) or timeout <= 0):
            raise RunError("timeout must be a positive integer", code=2)

        steps = plan.get("steps")
        if not isinstance(steps, list) or not steps:
            raise RunError("plan requires non-empty steps[]", code=2)
        self.steps = []
        seen = set()
        for index, raw_step in enumerate(steps):
            if not isinstance(raw_step, dict):
                raise RunError(f"step {index} must be an object", code=2)
            if "depends_on" in raw_step and raw_step["depends_on"] is not None:
                raise RunError("depends_on is not supported", code=2)
            sid = raw_step.get("step_id")
            if not isinstance(sid, str) or not sid.strip() or sid in seen:
                raise RunError(f"invalid or duplicate step_id at index {index}", code=2)
            seen.add(sid)
            step = dict(raw_step)
            for key in ("title", "provider", "brief"):
                if not isinstance(step.get(key), str) or not step[key].strip():
                    raise RunError(f"step {sid}: invalid {key}", code=2)
            allow = step.get("allow", [])
            if not isinstance(allow, list) or not all(isinstance(p, str) and p for p in allow):
                raise RunError(f"step {sid}: allow must be a list of paths", code=2)
            step["allow"] = allow
            for key in ("thinking", "mode"):
                if step.get(key) is not None and not isinstance(step[key], str):
                    raise RunError(f"step {sid}: {key} must be a string", code=2)
            step_timeout = step.get("timeout", timeout if timeout is not None else 540)
            if not isinstance(step_timeout, int) or isinstance(step_timeout, bool) or step_timeout <= 0:
                raise RunError(f"step {sid}: timeout must be a positive integer", code=2)
            setup_cmd = step.get("setup_cmd")
            if setup_cmd is not None:
                if isinstance(setup_cmd, str):
                    if not setup_cmd.strip():
                        raise RunError(f"step {sid}: setup_cmd must not be empty", code=2)
                elif isinstance(setup_cmd, list) and setup_cmd and all(
                    isinstance(x, str) and x for x in setup_cmd
                ):
                    pass
                else:
                    raise RunError(f"step {sid}: setup_cmd must be a string or list", code=2)
            step["setup_cmd"] = setup_cmd
            env = step.get("env")
            if env is not None and not isinstance(env, dict):
                raise RunError(f"step {sid}: env must be an object", code=2)
            step["env"] = env
            self.steps.append(step)

        if self.state_path.exists():
            try:
                self.state = json.loads(self.state_path.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError) as exc:
                raise RunError(f"invalid state: {exc}", code=2)
            if self.state.get("plan_sha256") and self.state["plan_sha256"] != self.plan_digest:
                raise RunError("state belongs to a different plan", code=2)
            if run_id and self.state.get("run_id") != run_id:
                raise RunError("state belongs to a different run", code=2)
            if not isinstance(self.state.get("steps"), dict):
                raise RunError("invalid state steps", code=2)
            self.run_id = self.state.get("run_id") or run_id
            if not self.run_id:
                raise RunError("state has no run_id", code=2)
            self.base_sha = self.state.get("base_sha") or ""
            if not self.base_sha:
                raise RunError("state has no base_sha", code=2)
            self.state["run_id"] = self.run_id
            self.state["repo_root"] = str(self.repo_root)
            self.state["max_parallel"] = self.max_parallel
            self.state.setdefault("worktrees", [])
            self.state.setdefault("prediction", None)
            self.state.setdefault("merged_steps", [])
            self.state.setdefault("cleaned_steps", [])
            for step in self.steps:
                self.state["steps"].setdefault(step["step_id"], self._new_row())
        else:
            self.run_id = run_id or f"r{datetime.datetime.now():%Y%m%d%H%M%S}-{secrets.token_hex(2)}"
            with working_dir(str(self.repo_root)):
                self.base_sha = git_head()
            if not self.base_sha:
                raise RunError("cannot resolve git HEAD (base_sha)", code=2)
            self.state = {
                "run_id": self.run_id,
                "plan_sha256": self.plan_digest,
                "repo_root": str(self.repo_root),
                "base_sha": self.base_sha,
                "max_parallel": self.max_parallel,
                "started_at": datetime.datetime.now(datetime.timezone.utc).isoformat(),
                "worktrees": [],
                "steps": {s["step_id"]: self._new_row() for s in self.steps},
                "prediction": None,
                "merged_steps": [],
                "cleaned_steps": [],
            }

    @staticmethod
    def _new_row():
        return {
            "status": "pending",
            "agent_id": "",
            "worker_id": "",
            "attempt_id": "",
            "worktree_path": "",
            "branch": "",
            "setup_done": False,
            "reply_summary": "",
            "archived": False,
            "error": "",
        }

    def save(self):
        atomic_write(self.state_path, json.dumps(self.state, ensure_ascii=False, indent=2))

    def _planned_branch(self, step_id):
        safe_run = re.sub(r"[^A-Za-z0-9._-]+", "-", self.run_id).strip("-") or "run"
        safe_step = re.sub(r"[^A-Za-z0-9._-]+", "-", step_id).strip("-") or "step"
        return f"{self.branch_prefix}/{safe_run}/{safe_step}"

    def dry_run(self):
        lines = [
            f"PARALLEL RUN: {self.run_id} | repo: {self.repo_root} | "
            f"base_sha: {self.base_sha[:12]} | max_parallel: {self.max_parallel}",
            "STEP | PROFILE | BRANCH | SETUP",
        ]
        for step in self.steps:
            profile = step["provider"]
            if step.get("thinking"):
                profile += f" ({step['thinking']})"
            setup = step.get("setup_cmd")
            if isinstance(setup, list):
                setup = " ".join(setup)
            lines.append(" | ".join([
                step["step_id"],
                profile,
                self._planned_branch(step["step_id"]),
                setup or "-",
            ]))
        print(cap_output("\n".join(lines), OUTPUT_LIMIT))

    def _write_brief(self, step_id, brief):
        text = brief.strip()
        if "[STEP_ID:" not in text:
            text = f"[STEP_ID: {step_id}]\n{text}"
        if not ("Verification: pass | fail | skipped" in text or "검증: 통과" in text):
            text += (
                f"\n\nReply in <= 8 lines using exactly one ID and one status line:\n"
                f"ID: {step_id}\nStatus: done | blocked\nChanged: <files>\n"
                "Verification: pass | fail | skipped\nChecks: <one line>\nNotes: <blocker or none>"
            )
        path = (
            Path(tempfile.gettempdir())
            / f"orche-{safe_key(self.run_id)}-{safe_key(step_id)}.brief.txt"
        )
        atomic_write(path, text + "\n")
        return path

    def _worktree_for(self, step_id):
        for wt_info in self.state["worktrees"]:
            if wt_info.get("step_id") == step_id:
                return wt_info
        return None

    def _start_step(self, wt, step, row):
        sid = step["step_id"]
        try:
            wt_info = self._worktree_for(sid)
            if wt_info is None:
                wt_info = wt.create_worktree(
                    self.repo_root,
                    self.run_id,
                    sid,
                    self.base_sha,
                    worktree_root=self.worktree_root,
                    branch_prefix=self.branch_prefix,
                )
                self.state["worktrees"].append(wt_info)
                row["worktree_path"] = str(wt_info.get("path", ""))
                row["branch"] = str(wt_info.get("branch", ""))
                self.save()
            env = wt.build_worktree_env(wt_info, step.get("env"))
            if step.get("setup_cmd") is not None and not row.get("setup_done"):
                setup_res = wt.run_setup(
                    wt_info, step["setup_cmd"], env=env, timeout=step["timeout"]
                )
                if isinstance(setup_res, dict) and (
                    setup_res.get("ok") is False or setup_res.get("returncode", 0) != 0
                ):
                    msg = setup_res.get("error") or setup_res.get("stderr") or "setup_cmd failed"
                    row.update(status="FAILED", error=str(msg)[:300])
                    self.save()
                    return
                row["setup_done"] = True
                self.save()
            spec = dict(
                step_id=sid,
                title=step["title"],
                provider=step["provider"],
                cwd=str(wt_info["path"]),
                mode=step.get("mode"),
                thinking=step.get("thinking"),
            )
            prompt = self._write_brief(sid, step["brief"]).read_text(encoding="utf-8")
            dispatch(self.run_id, spec, prompt, row, self.save, key="agent_id", phase="impl", env=env)
        except (wt.WorktreeError, ProfileError, OSError, ValueError, KeyError, TypeError) as exc:
            row.update(status="FAILED", error=str(exc)[:300])
            self.save()

    def _observe_step(self, step, row):
        sid = step["step_id"]
        try:
            store = recover(self.run_id, row)
            state = current(store, row)
        except (OSError, ValueError, KeyError) as exc:
            row.update(status="FAILED", error=str(exc)[:300])
            self.save()
            return
        status = state["status"]
        if status in INPUT:
            row.update(status="NEEDS_INPUT", error=permission_summary(store, state))
            self.save()
        elif status == rt.COMPLETED:
            agent_id = row.get("agent_id") or row.get("worker_id")
            text = extract_reply(agent_id, 60)
            row["reply_summary"] = "\n".join(text.splitlines()[:8])[:800]
            ok, reason = matches_expected(text, sid, "impl")
            if ok:
                token = next(
                    (m[1] for line in clean_lines(text) if (m := STATUS_LINE_RE.match(line))), ""
                ).lower().rstrip(".").strip()
                if token in ("완료", "done"):
                    with working_dir(row['worktree_path']):
                        _, rc, error = check_files({'git': True, 'head': self.base_sha},
                                                   step['allow'], False, False)
                    row.update(status='FAILED' if rc else 'DONE', error=error)
                    row["archived"], _ = archive_quietly(agent_id)
                else:
                    row.update(status="FAILED", error=token or "blocked")
            else:
                row.update(status="FAILED", error=reason[:300])
            self.save()
        elif status in rt.TERMINAL_STATES:
            row.update(status="FAILED", error=status)
            self.save()
        elif row['status'] == 'NEEDS_INPUT':
            row.update(status='RUNNING', error='', started_at_epoch=time.time())
            self.save()

    def _stopped(self, row):
        if not row.get('worker_id'):
            return True
        try:
            store = recover(self.run_id, row)
            deadline = time.monotonic() + 3
            while is_locked(store.lock_path) and time.monotonic() < deadline:
                time.sleep(.05)
            status = current(store, row)['status']
            # RETRY_WITH_APPROVAL is published after the child exits, before unlock.
            return status in rt.TERMINAL_STATES and not is_locked(store.lock_path)
        except (OSError, ValueError, KeyError):
            return False

    def execute(self, timeout=None):
        wt = _require_worktrees()
        rows = self.state['steps']
        previous = (self.state.get('prediction') or {}).get('worktrees', {})
        merged = self.state.get('merged_steps', [])
        if merged:
            saved = self.state.setdefault('merged_snapshots', {})
            saved.update({sid: previous[sid] for sid in merged if sid in previous})
        self.state['prediction'] = None
        pending = [s for s in self.steps if rows[s['step_id']]['status'] == 'pending']
        by_id = {s['step_id']: s for s in self.steps}
        for step in self.steps:
            step.setdefault('timeout', timeout or self.default_timeout or 540)
        live = ('launching', 'RUNNING', 'NEEDS_INPUT')
        timed_out = False
        active = [sid for sid, row in rows.items() if row['status'] in live]
        while pending or active:
            while pending and len(active) < self.max_parallel:
                step = pending.pop(0)
                sid = step['step_id']
                row = rows[sid]
                row['started_at_epoch'] = time.time()
                self._start_step(wt, step, row)
                if row['status'] in live:
                    active.append(sid)

            for sid in active[:]:
                row = rows[sid]
                step = by_id[sid]
                row.setdefault('started_at_epoch', time.time())
                self._observe_step(step, row)
                if row['status'] in ('launching', 'RUNNING') and time.time() >= row['started_at_epoch'] + step['timeout']:
                    timed_out = True
                    cancel_worker(recover(self.run_id, row))
                    if not self._stopped(row):
                        row['error'] = 'Timeout; worker stop not confirmed'
                        self.save()
                        return 124
                    row.update(status='FAILED', error='Timeout')
                    self.save()
                if row['status'] not in live:
                    active.remove(sid)
            if pending and len(active) < self.max_parallel:
                continue
            if all(rows[sid]['status'] == 'NEEDS_INPUT' for sid in active):
                break
            time.sleep(.15)

        if not active and all(self._stopped(row) for row in rows.values()):
            try:
                excluded = set(self.state.get('cleaned_steps', [])) | set(merged)
                remaining = [item for item in self.state['worktrees']
                             if item['step_id'] not in excluded]
                prediction = wt.predict_conflicts(self.repo_root, self.base_sha, remaining)
                # A completed worktree may have changed while another step awaited input.
                for sid, snapshot_info in prediction['worktrees'].items():
                    if rows[sid]['status'] != 'DONE':
                        continue
                    root = snapshot_info['path']
                    allowed = {os.path.relpath(os.path.join(root, p), root)
                               for p in by_id[sid]['allow']}
                    outside = [p for p in snapshot_info['changed_files']
                               if os.path.normpath(p) not in allowed]
                    if outside:
                        rows[sid].update(status='FAILED', error='UNEXPECTED: ' + ', '.join(outside))
                if merged:
                    prediction['worktrees'].update({sid: saved[sid] for sid in merged})
                    del self.state['merged_snapshots']
                self.state['prediction'] = prediction
            except Exception as exc:
                self.state['prediction'] = {'error': str(exc)[:300] or type(exc).__name__}
        elif not active:
            self.state['prediction'] = {'error': 'Worker stop not confirmed'}

        self.save()

        lines = [
            f"PARALLEL RUN: {self.run_id} | base_sha: {self.base_sha[:12]} | "
            f"max_parallel: {self.max_parallel}"
        ]
        for step in self.steps:
            sid = step["step_id"]
            row = self.state["steps"][sid]
            parts = [sid, row["status"]]
            if row.get("branch"):
                parts.append(row["branch"])
            if row.get("error"):
                parts.append(row["error"])
            lines.append(" ".join(parts))

        pred = self.state.get("prediction")
        if isinstance(pred, dict):
            if pred.get("error"):
                lines.append(f"PREDICTION: error ({pred['error']})")
            elif pred.get("conflicts"):
                lines.append(f"PREDICTION: {len(pred['conflicts'])} conflict(s)")
            else:
                lines.append("PREDICTION: clean")

        lines.append(f"NEXT: merge --state {self.state_path} --approve [--commit] [--step <id>]")
        lines.append(f"      clean --state {self.state_path} --approve [--force] [--step <id>]")
        print(cap_output(
            "\n".join(lines), OUTPUT_LIMIT,
            self.state_path.with_name(self.state_path.name + ".log"),
        ))

        if timed_out:
            return 124
        if not pred or 'error' in pred:
            return 1
        if all(self.state["steps"][s["step_id"]]["status"] == "DONE" for s in self.steps):
            return 0
        return 1


def _load_parallel_state(state_path):
    path = Path(state_path).resolve()
    try:
        state = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise RunError(f"cannot read state: {exc}", code=2)
    if not isinstance(state, dict) or not state.get("repo_root"):
        raise RunError("invalid parallel run state (missing repo_root)", code=2)
    return path, state


def _parallel_lock(path):
    return file_lock('run-parallel-' + hashlib.sha256(str(path.resolve()).encode()).hexdigest())


def cmd_run_parallel(args):
    try:
        if args.dry_run:
            ParallelRun(args.plan, args.state, args.run_id, args.max_parallel, args.timeout).dry_run()
            return
        with _parallel_lock(args.state):
            run = ParallelRun(args.plan, args.state, args.run_id, args.max_parallel, args.timeout)
            rc = run.execute(args.timeout)
    except RunError as exc:
        sys.stderr.write(f"run-parallel: {exc}\n")
        sys.exit(exc.code)
    except (OSError, ValueError, KeyError, TypeError, ProfileError) as exc:
        sys.stderr.write(f"run-parallel: {exc}\n")
        sys.exit(2)
    sys.exit(rc)


def cmd_merge(args):
    try:
        wt = _require_worktrees()
        with _parallel_lock(args.state):
            state_path, state = _load_parallel_state(args.state)
            result = wt.merge_worktrees(
                Path(state['repo_root']), state, approve=args.approve, commit=args.commit,
                step_ids=args.step, save=lambda: atomic_write_json(state_path, state),
            )
            if result.get('merged_steps'):
                atomic_write(state_path, json.dumps(state, ensure_ascii=False, indent=2))
        print(cap_output(json.dumps(result, ensure_ascii=False, indent=2)))
        if isinstance(result, dict) and result.get("ok") is False:
            sys.exit(1)
    except RunError as exc:
        sys.stderr.write(f"merge: {exc}\n")
        sys.exit(exc.code)
    except (OSError, ValueError, KeyError, TypeError, RuntimeError) as exc:
        sys.stderr.write(f"merge: {exc}\n")
        sys.exit(2)


def cmd_clean(args):
    try:
        wt = _require_worktrees()
        with _parallel_lock(args.state):
            state_path, state = _load_parallel_state(args.state)
            result = wt.clean_worktrees(
                Path(state['repo_root']), state, approve=args.approve, force=args.force,
                step_ids=args.step, save=lambda: atomic_write_json(state_path, state),
            )
            if result.get('cleaned'):
                state['last_clean'] = result
                atomic_write(state_path, json.dumps(state, ensure_ascii=False, indent=2))
        print(cap_output(json.dumps(result, ensure_ascii=False, indent=2)))
        if isinstance(result, dict) and result.get("ok") is False:
            sys.exit(1)
    except RunError as exc:
        sys.stderr.write(f"clean: {exc}\n")
        sys.exit(exc.code)
    except (OSError, ValueError, KeyError, TypeError, RuntimeError) as exc:
        sys.stderr.write(f"clean: {exc}\n")
        sys.exit(2)


