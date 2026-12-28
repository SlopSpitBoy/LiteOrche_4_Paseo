"""Command-line interface for the standalone coordinator."""

import argparse
import datetime
import hashlib
import json
from pathlib import Path
import re
import secrets
import sys
import tempfile

from . import orchestration as engine, profiles, runtime as rt, usage
from .git_checks import GitError
from .supervisor import cancel_worker, wait_worker
from .platform_compat import resolve_safe_executable


def detect_cli(name):
    try:
        return resolve_safe_executable(name)
    except (OSError, ValueError):
        return None


def create_once(path, text, dry_run):
    if dry_run:
        action = 'Would keep' if path.exists() or path.is_symlink() else 'Would create'
    else:
        path.parent.mkdir(parents=True, exist_ok=True)
        try:
            with path.open('x', encoding='utf-8') as stream:
                stream.write(text)
            action = 'Created'
        except FileExistsError:
            action = 'Already exists; kept unchanged:'
    print(action, path)


def cmd_init(args):
    roster = {name: {'provider': name} for name in profiles.AUTH_HINTS if detect_cli(name)}
    print('Detected:', ', '.join(roster) or 'none')
    print('Proposed profiles (CLI defaults):')
    print(profiles.format_profiles_table(roster))
    print('omp is not a built-in provider; install pi for the pi profile.')
    if not roster:
        print('No supported CLI found. Install one on PATH, then run init if the file is absent')
        print('or add a profile manually if it already exists.')
    config = profiles.default_home() / profiles.GLOBAL_FILENAME
    create_once(config, json.dumps({'profiles': roster}, indent=2) + '\n', args.dry_run)
    if args.workflow:
        for filename, title in [('PLAN.md', 'Plan'), ('BOARD.md', 'Progress'), ('NOTES.md', 'Notes')]:
            create_once(Path('workflow') / filename, '# ' + title + '\n', args.dry_run)


def cmd_doctor(args):
    print('CLI / authentication hints (not verified):')
    for name in profiles.AUTH_HINTS:
        print(f"  {name}: {detect_cli(name) or 'not found'}; auth: {profiles.auth_hint(name)}")
    roster = profiles.check_profiles(Path.cwd())
    if not roster:
        print('Profiles: none. Run init or add a profile to profiles.json.')
    missing = set()
    for name, entry in roster.items():
        provider = entry['provider']
        if not detect_cli(entry.get('executable') or provider):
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
    print(profiles.format_profiles_table(profiles.load_profiles(project_dir=Path.cwd())))


def cmd_usage(args):
    summary = usage.summarize_usage(rt.runtime_root(), args.since_hours)
    summary['probes'] = usage.load_and_run_usage_probes()
    print(engine.cap_output(json.dumps(summary, ensure_ascii=False, indent=2)))


def cmd_launch(args):
    prompt = args.brief_file.read_text(encoding='utf-8')
    print(engine.dispatch(args.run_id, vars(args), prompt, {}, lambda: None))


def cmd_send(args):
    engine.send(args.agent_id, args.brief_file.read_text(encoding='utf-8'))


def cmd_inspect(args):
    store = engine.lookup(args.agent_id)
    state = engine.current(store, {})
    tokens = state.get('usage') or {}
    ctx = sum(tokens.get(k) or 0 for k in ('input_tokens', 'cached_tokens', 'output_tokens'))
    updated = state.get('updated_at')
    now = datetime.datetime.now(datetime.timezone.utc)
    idle = int((now - parse_iso_utc(updated)).total_seconds()) if updated else 9999
    print('status:', state['status'], 'ctx:', ctx if tokens else 'unknown', 'idle_sec:', idle)
    if state['status'] in engine.INPUT:
        print(engine.cap_output(engine.permission_summary(store, state)))


def cmd_wait(args):
    store = engine.lookup(args.agent_id)
    try:
        result = wait_worker(store, args.timeout)
    except TimeoutError:
        cmd_inspect(args)
        return 124
    if result['status'] != rt.COMPLETED:
        cmd_inspect(args)
        return 1


def cmd_approve(args):
    engine.approve(engine.lookup(args.agent_id), args.attempt_id, args.request_id,
                   args.decision, args.sandbox, out=sys.stdout)


def cmd_cancel(args):
    store = engine.lookup(args.agent_id)
    with engine.acquire_lock(store.worker_dir / 'dispatch.lock'):
        state = store.read_state()
        if state['status'] == rt.RETRY_WITH_APPROVAL:
            store.write_state(dict(state, status=rt.CANCELLED))
        else:
            cancel_worker(store)
        print(store.read_state()['status'])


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


def cmd_cleanup(args):
    workers = rt.runtime_root() / 'runs' / rt._component(args.run_id) / 'workers'
    count, skipped = 0, []
    for path in workers.glob('*/state.json'):
        store = engine.lookup(path.parent.name, args.run_id)
        if engine.archived(store):
            continue
        ok, _ = engine.archive_quietly(store.worker_id)
        if ok:
            count += 1
        else:
            skipped.append(f'{store.worker_id}({store.check_liveness()})')
    print('ARCHIVED:', count, 'SKIPPED_NON_IDLE:', ', '.join(skipped) or 'none')


def cmd_ask(args):
    question = read_question(args.question)
    if not question.strip():
        raise ValueError('empty question')
    worker = engine.dispatch(args.run_id, dict(vars(args), read_only=True),
                             build_ask_prompt(question), {}, lambda: None)
    args.agent_id = worker
    rc = cmd_wait(args)
    if rc:
        print('WORKER:', worker, file=sys.stderr)
        return rc
    reply = engine.extract_reply(worker)
    engine.archive_quietly(worker)
    if not reply.strip():
        print('ask: empty reply', file=sys.stderr)
        return 1
    print(cap_ask_output(reply))


def parse_iso_utc(ts):
    s = ts.replace("Z", "+00:00")
    s = re.sub(r"\.(\d+)", lambda m: "." + m.group(1)[:6].ljust(6, "0"), s)
    return datetime.datetime.fromisoformat(s)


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


def build_ask_prompt(question):
    return (
        "You are a read-only investigator. Do NOT edit, create, or delete any files.\n"
        f"Question: {question.strip()}\n\n"
        "Rules:\n"
        "- Inspect files directly as needed. Never modify the repository.\n"
        "- Support every factual claim with file:line evidence.\n"
        "- Keep the answer concise (<= 15 lines).\n"
        "- End with exactly one line: Unverified: <items you could not verify, or none>\n"
    )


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


def cmd_run_id(_args):
    print(f"r{datetime.datetime.now():%Y%m%d%H%M%S}-{secrets.token_hex(2)}")


def main(argv=None):
    parser = argparse.ArgumentParser(description="Standalone LiteOrche coordinator.")
    sub = parser.add_subparsers(dest="cmd", required=True)

    init = sub.add_parser('init', help='Create missing profiles without launching CLIs')
    init.add_argument('--dry-run', action='store_true', help='Preview without writing files')
    init.add_argument('--workflow', action='store_true', help='Also create missing workflow files')
    init.set_defaults(func=cmd_init)
    doctor = sub.add_parser('doctor', allow_abbrev=False, help='Check CLIs, profiles and local auth hints')
    doctor.add_argument('--smoke', action='store_true', help='Send one model request (uses tokens)')
    doctor.add_argument('--profile', help='Configured profile required for --smoke')
    doctor.set_defaults(func=cmd_doctor)
    sub.add_parser("profiles").set_defaults(func=cmd_profiles)
    p_usage = sub.add_parser('usage')
    p_usage.add_argument('--since-hours', type=float)
    p_usage.set_defaults(func=cmd_usage)

    approve = sub.add_parser('approve')
    approve.add_argument('agent_id')
    approve.add_argument('--attempt-id', required=True)
    approve.add_argument('--request-id', required=True)
    approve.add_argument('--decision', choices=('allow', 'deny'), required=True)
    approve.add_argument('--sandbox', choices=('read-only', 'workspace-write'),
                         help='Codex sandbox for one retry only, not a single-command grant')
    approve.set_defaults(func=cmd_approve)

    cancel = sub.add_parser('cancel')
    cancel.add_argument('agent_id')
    cancel.set_defaults(func=cmd_cancel)

    sub.add_parser("run-id").set_defaults(func=cmd_run_id)

    launch = sub.add_parser("launch")
    for name in ("run-id", "title", "provider"):
        launch.add_argument(f"--{name}", required=True)
    for name in ("mode", "thinking", "cwd", "step-id"):
        launch.add_argument(f"--{name}")
    launch.add_argument("--brief-file", type=Path, required=True)
    launch.set_defaults(func=cmd_launch)

    send = sub.add_parser("send")
    send.add_argument("agent_id")
    send.add_argument("--brief-file", type=Path, required=True)
    send.set_defaults(func=cmd_send)

    wait = sub.add_parser("wait")
    wait.add_argument("agent_id")
    wait.add_argument("--timeout", type=int, default=540)
    wait.set_defaults(func=cmd_wait)

    p_ins = sub.add_parser("inspect")
    p_ins.add_argument("agent_id")
    p_ins.set_defaults(func=cmd_inspect)

    p_rep = sub.add_parser("reply")
    p_rep.add_argument("agent_id")
    p_rep.add_argument("--tail", type=int, default=20)
    p_rep.add_argument("--expect", default="")
    p_rep.add_argument("--kind", choices=["impl", "review"], default="")
    p_rep.set_defaults(func=engine.cmd_reply)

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
    p_cln.add_argument("run_id")
    p_cln.set_defaults(func=cmd_cleanup)

    lock = sub.add_parser("lock")
    lock.add_argument("key")
    lock.add_argument("command", nargs=argparse.REMAINDER)
    lock.set_defaults(func=engine.cmd_lock)

    batch = sub.add_parser("run-batch")
    batch.add_argument("--run-id", required=True)
    batch.add_argument("--spec", type=Path, required=True)
    batch.add_argument("--state", type=Path, required=True)
    batch.add_argument("--timeout", type=int, default=540)
    batch.set_defaults(func=engine.cmd_run_batch)

    p_peek = sub.add_parser("peek")
    p_peek.add_argument("file")
    p_peek.add_argument("--start", type=int, default=1)
    p_peek.add_argument("--lines", type=int, default=200)
    p_peek.set_defaults(func=cmd_peek)

    p_ask = sub.add_parser("ask")
    p_ask.add_argument("--run-id", required=True)
    p_ask.add_argument("--provider", required=True)
    p_ask.add_argument("--thinking")
    p_ask.add_argument("--cwd")
    p_ask.add_argument("--timeout", type=int, default=180)
    p_ask.add_argument("--question", required=True)
    p_ask.set_defaults(func=cmd_ask)

    p_run = sub.add_parser("run")
    p_run.add_argument("--plan", type=Path, required=True)
    p_run.add_argument("--state", type=Path, required=True)
    p_run.add_argument("--run-id")
    p_run.add_argument("--dry-run", action="store_true")
    p_run.add_argument("--notify-agent")
    p_run.set_defaults(func=engine.cmd_run)

    p_rp = sub.add_parser("run-parallel")
    p_rp.add_argument("--plan", type=Path, required=True,
                      help='Each step requires allow; an empty list forbids file changes.')
    p_rp.add_argument("--state", type=Path, required=True)
    p_rp.add_argument("--run-id")
    p_rp.add_argument("--max-parallel", type=int)
    p_rp.add_argument("--timeout", type=int)
    p_rp.add_argument("--dry-run", action="store_true")
    p_rp.set_defaults(func=engine.cmd_run_parallel)

    p_merge = sub.add_parser("merge")
    p_merge.add_argument("--state", type=Path, required=True)
    p_merge.add_argument("--approve", action="store_true")
    p_merge.add_argument("--commit", action="store_true")
    p_merge.add_argument("--step", action="append")
    p_merge.set_defaults(func=engine.cmd_merge)

    p_clean = sub.add_parser("clean")
    p_clean.add_argument("--state", type=Path, required=True)
    p_clean.add_argument("--approve", action="store_true")
    p_clean.add_argument("--force", action="store_true")
    p_clean.add_argument("--step", action="append")
    p_clean.set_defaults(func=engine.cmd_clean)

    args = parser.parse_args(argv)
    try:
        return args.func(args) or 0
    except GitError as exc:
        sys.stderr.write(f'{exc}\n')
        return 1
    except TimeoutError as exc:
        print(f'{args.cmd}: {exc}', file=sys.stderr)
        return 124
    except (OSError, ValueError, KeyError, TypeError, profiles.ProfileError) as exc:
        print(f'{args.cmd}: {exc}', file=sys.stderr)
        return 2
