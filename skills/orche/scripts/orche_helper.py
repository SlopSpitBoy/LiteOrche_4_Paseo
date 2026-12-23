#!/usr/bin/env python3
"""Compact Paseo CLI helper for the orche coordinator skill."""

import argparse
from contextlib import contextmanager
import datetime
import errno
import hashlib
import json
import os
import re
import secrets
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path


def run_paseo(*args, expect_json=True):
    cli = os.environ.get("PASEO_CLI", "paseo")
    exe = shutil.which(cli) or cli
    res = subprocess.run(
        [exe, *args], capture_output=True, encoding="utf-8", errors="replace"
    )
    if res.returncode != 0:
        err = (res.stderr or res.stdout).strip()
        sys.stderr.write(f"paseo {args[0]} failed: {err}\n")
        sys.exit(res.returncode or 1)
    if not expect_json:
        return res.stdout
    try:
        return json.loads(res.stdout)
    except json.JSONDecodeError as exc:
        snippet = res.stdout.strip().replace("\n", " ")[:160]
        sys.stderr.write(
            f"paseo {' '.join(args)} returned invalid JSON ({exc.msg}): {snippet}\n"
        )
        sys.exit(1)


def parse_iso_utc(ts):
    s = ts.replace("Z", "+00:00")
    s = re.sub(r"\.(\d+)", lambda m: "." + m.group(1)[:6].ljust(6, "0"), s)
    return datetime.datetime.fromisoformat(s)


OUTPUT_LIMIT = 3072
PEEK_MAX_LINES = 200
PEEK_MAX_BYTES = 8192
ASK_LIMIT = 2048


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


def wait_agent_status(agent_id, timeout):
    try:
        data = run_paseo("wait", "--timeout", str(timeout), "--json", agent_id)
    except SystemExit as exc:
        return "timeout" if exc.code == 124 else "error"
    status = data.get("status") if isinstance(data, dict) else None
    if status in ("idle", "completed"):
        return status
    if status == "timeout":
        return "timeout"
    return status or "error"


def check_worker_status(status, label, timeout):
    if status == "timeout":
        raise RunError(f"{label} timeout after {timeout}s", code=124)
    if status not in ("idle", "completed"):
        raise RunError(f"{label} worker status: {status}")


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


def archive_quietly(agent_id):
    try:
        run_paseo("archive", agent_id, expect_json=False)
        return True, ""
    except SystemExit as exc:
        return False, f"archive failed ({exc.code})"


def cmd_ask(args):
    try:
        question = read_question(args.question)
    except OSError as exc:
        sys.stderr.write(f"ask: cannot read question: {exc}\n")
        sys.exit(2)
    if not question.strip():
        sys.stderr.write("ask: empty question\n")
        sys.exit(2)
    brief_path = (
        Path(tempfile.gettempdir())
        / f"orche-{safe_key(args.run_id)}-ask-{secrets.token_hex(3)}.txt"
    )
    atomic_write(brief_path, build_ask_prompt(question))
    reply = ""
    try:
        agent_id = launch_worker(argparse.Namespace(
            run_id=args.run_id, title="[Orche] ask", provider=args.provider,
            mode=getattr(args, "mode", None), thinking=args.thinking,
            cwd=args.cwd, step_id=None, brief_file=brief_path))
        if not agent_id:
            raise ValueError("missing worker ID")
        status = wait_agent_status(agent_id, args.timeout)
        if status == "timeout":
            archive_quietly(agent_id)
            sys.stderr.write(f"ask: timeout after {args.timeout}s\n")
            sys.exit(124)
        if status not in ("idle", "completed"):
            archive_quietly(agent_id)
            sys.stderr.write(f"ask: worker status: {status}\n")
            sys.exit(1)
        reply = extract_reply(agent_id, 60)
        archive_quietly(agent_id)
    except (OSError, ValueError) as exc:
        sys.stderr.write(f"ask: {exc}\n")
        sys.exit(2)
    finally:
        brief_path.unlink(missing_ok=True)
    if not reply.strip():
        sys.stderr.write("ask: empty reply\n")
        sys.exit(1)
    print(cap_ask_output(reply, ASK_LIMIT))


def cmd_profiles(_args):
    home = os.path.expanduser(os.environ.get("PASEO_HOME", "~/.paseo"))
    cfg_path = os.path.join(home, "config.json")
    with open(cfg_path, encoding="utf-8") as f:
        data = json.load(f)
    for p in data.get("daemon", {}).get("agentProfiles", []):
        print(
            p.get("name"),
            "|",
            p.get("provider"),
            "|",
            p.get("model"),
            "|mode:",
            p.get("modeId"),
            "|think:",
            p.get("thinkingOptionId"),
            "|",
            p.get("notes", ""),
        )


def cmd_usage(_args):
    now = datetime.datetime.now(datetime.timezone.utc)
    for r in run_paseo("usage", "ls", "--json"):
        rep = r.get("report") or {}
        ls = r.get("lastSuccessful") or {}
        use_live = bool(rep.get("windows"))
        wins = (
            rep.get("windows")
            if use_live
            else (ls.get("windows") or (ls.get("report") or {}).get("windows") or [])
        )
        ts = (r.get("fetchedAt") if use_live else r.get("successfulAt")) or ""
        age = int((now - parse_iso_utc(ts)).total_seconds() // 60) if ts else 9999
        label = (r.get("account") or {}).get("label") or "-"
        compact = [
            (w.get("shortLabel") or w.get("id"), w.get("durationSeconds"), w.get("usedPct"))
            for w in wins
        ]
        print(r.get("sourceId"), "|", label, "|age_min:", age, "|", compact)


def cmd_run_id(_args):
    print(f"r{datetime.datetime.now():%Y%m%d%H%M%S}-{secrets.token_hex(2)}")


def launch_worker(args):
    cmd = ["run", "--no-wait", "-q", "--label", f"orche_run={args.run_id}",
           "--title", args.title, "--provider", args.provider]
    if getattr(args, "step_id", None):
        cmd.extend(["--label", f"orche_step={args.step_id}"])
    for name in ("mode", "thinking", "cwd"):
        value = getattr(args, name, None)
        if value:
            cmd.extend([f"--{name}", value])
    brief = args.brief_file.read_text(encoding="utf-8")
    return run_paseo(*cmd, "--", brief, expect_json=False).strip()


def cmd_launch(args):
    print(launch_worker(args))


def cmd_send(args):
    brief = args.brief_file.read_text(encoding="utf-8")
    run_paseo("send", "--no-wait", args.agent_id, "--", brief, expect_json=False)


def cmd_wait(args):
    try:
        d = run_paseo("wait", "--timeout", str(args.timeout), "--json", args.agent_id)
        status = d.get("status") if isinstance(d, dict) else None
        if status not in ("idle", "completed"):
            sys.stderr.write(f"paseo wait status: {status}\n")
            sys.exit(124 if status == "timeout" else 1)
    except SystemExit as failure:
        try:
            cmd_inspect(args)
        finally:
            raise failure


def cmd_inspect(args):
    now = datetime.datetime.now(datetime.timezone.utc)
    d = run_paseo("inspect", "--json", args.agent_id)
    status = d.get("Status") or d.get("status") or "unknown"
    u = d.get("LastUsage") or {}
    ctx = (
        (u.get("InputTokens") or 0)
        + (u.get("CachedTokens") or 0)
        + (u.get("OutputTokens") or 0)
        if u
        else -1
    )
    t = d.get("UpdatedAt")
    idle = int((now - parse_iso_utc(t)).total_seconds()) if t else 9999
    print("status:", status, "ctx:", ctx if ctx >= 0 else "unknown", "idle_sec:", idle)


USER_TYPES = {"user_message", "user"}
STATUS_BY_KIND = {
    "impl": {"완료", "막힘", "done", "blocked"},
    "review": {"통과", "수정필요", "pass", "needs-fix"},
}
ID_LINE_RE = re.compile(r"(?i)^\s*-?\s*(?:ID|STEP_ID|\[STEP_ID)\s*:\s*(.*?)\s*$")
STATUS_LINE_RE = re.compile(r"(?i)^\s*-?\s*(?:상태|status)\s*:\s*(.*?)\s*$")
VERIFY_LINE_RE = re.compile(r"(?i)^\s*-?\s*(?:검증|verification|verify)\s*:\s*(.*?)\s*$")


def latest_turn(items):
    last_user = max(
        (i for i, it in enumerate(items) if it.get("type") in USER_TYPES), default=-1
    )
    return items[last_user + 1 :]


def pick_reply(items):
    """Last assistant_message block after the last user message ('' if none)."""
    out = []
    for item in reversed(latest_turn(items)):
        if item.get("type") == "assistant_message":
            out.append(item.get("text", ""))
        elif out:
            break
    return "\n".join(reversed(out)).strip()


def extract_reply(agent_id, tail):
    return pick_reply(
        run_paseo("logs", "--json", "--tail", str(tail), agent_id).get("items", [])
    )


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


def check_files(snap, allow, no_commit, require_change):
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


def has_run_label(labels, run_id):
    if isinstance(labels, dict):
        return labels.get("orche_run") == run_id
    if isinstance(labels, list):
        return f"orche_run={run_id}" in labels
    return False


def cmd_archive(args):
    raw = run_paseo("ls", "--json")
    items = raw if isinstance(raw, list) else raw.get("items", [])
    agent = next((a for a in items if a.get("id") == args.agent_id), None)
    if agent is None:
        d = run_paseo("inspect", "--json", args.agent_id)
        if d.get("ArchivedAt") or d.get("archivedAt"):
            print("ARCHIVED: already")
            return
        sys.stderr.write(f"archive skipped: {args.agent_id} not active in run {args.run_id}\n")
        sys.exit(1)
    if not has_run_label(agent.get("labels"), args.run_id):
        sys.stderr.write(f"REFUSED: {args.agent_id} does not belong to run {args.run_id}\n")
        sys.exit(2)
    if agent.get("archivedAt"):
        print("ARCHIVED: already")
        return
    status = agent.get("status")
    if status not in ("idle", "completed"):
        print(f"SKIPPED_NON_IDLE: {args.agent_id}({status})")
        return
    run_paseo("archive", args.agent_id, expect_json=False)
    print(f"ARCHIVED: {args.agent_id}")


def cmd_cleanup(args):
    raw = run_paseo("ls", "--json")
    items = raw if isinstance(raw, list) else raw.get("items", [])
    archived = []
    skipped = []
    for a in items:
        if not has_run_label(a.get("labels"), args.run_id):
            continue
        if a.get("archivedAt"):
            continue
        aid = a.get("id")
        if a.get("status") not in ("idle", "completed"):
            skipped.append(f"{aid}({a.get('status')})")
            continue
        run_paseo("archive", aid, expect_json=False)
        archived.append(aid)
    if not skipped:
        with os.scandir(tempfile.gettempdir()) as entries:
            for entry in entries:
                if (entry.name.startswith(f"orche-{args.run_id}-")
                        and entry.name.endswith((".json", ".txt", ".log"))
                        and entry.is_file(follow_symlinks=False)):
                    os.remove(entry.path)
    print("ARCHIVED:", len(archived), "SKIPPED_NON_IDLE:", ", ".join(skipped) or "none")


def safe_key(key):
    if re.fullmatch(r"[A-Za-z0-9_.-]{1,100}", key):
        return key
    return hashlib.sha256(key.encode()).hexdigest()


@contextmanager
def file_lock(key):
    path = Path(tempfile.gettempdir()) / f"orche-lock-{safe_key(key)}.lock"
    # Keep the inode stable across owners and waiters.
    with path.open("a+b") as f:
        fd = f.fileno()
        if os.name == "nt":
            import msvcrt
            f.seek(0)
            while True:
                try:
                    msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
                    break
                except OSError as exc:
                    if exc.errno not in (errno.EACCES, errno.EAGAIN, errno.EDEADLK):
                        raise
                    time.sleep(0.2)
            try:
                yield
            finally:
                f.seek(0)
                msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
        else:
            import fcntl
            fcntl.flock(fd, fcntl.LOCK_EX)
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


def agents_by_id():
    raw = run_paseo("ls", "--json")
    items = raw if isinstance(raw, list) else raw.get("items", [])
    return {a["id"]: a for a in items if not a.get("archivedAt")}


def step_matches(agent, run_id, sid):
    labels = agent.get("labels")
    if not has_run_label(labels, run_id):
        return False
    if isinstance(labels, dict):
        return labels.get("orche_step") == sid
    return f"orche_step={sid}" in labels


NETWORK_ERROR = re.compile(
    r"timed out|ETIMEDOUT|ECONN|ENOTFOUND|network|socket|fetch failed|connection closed|502|503|504",
    re.I,
)
ACTIVE_STATUSES = {"running", "starting", "pending", "queued", "working", "in_progress"}


def failure_details(agent_id):
    logs = run_paseo("logs", "--json", "--tail", "20", agent_id)
    items = latest_turn(logs.get("items", []))
    reply = pick_reply(items)
    errors = []
    for item in items:
        kind = str(item.get("type", "")).lower()
        if "error" in kind or "system" in kind:
            errors.extend(str(item[k]) for k in ("text", "message", "error", "code", "content", "data")
                          if item.get(k))
        elif item.get("error"):
            errors.append(str(item["error"]))
    if not reply and logs.get("error"):
        errors.append(str(logs["error"]))
    return reply, "\n".join(errors)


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
        agents = None
        for sid, s in self.config.items():
            row = self.steps[sid]
            if row["agent_id"]:
                continue
            cwd = s["cwd"]
            snapshots = self.state["cwd_snapshots"]
            if cwd not in snapshots:
                with working_dir(cwd):
                    snapshots[cwd] = snapshot()
            if agents is None:
                agents = agents_by_id()
            matches = [aid for aid, a in agents.items() if step_matches(a, self.run_id, sid)]
            if len(matches) > 1:
                raise ValueError(f"ambiguous workers for {sid}")
            row["status"] = "launching"
            self.save()
            if matches:
                aid = matches[0]
            elif s.get("reuse_id"):
                aid = s["reuse_id"]
                agent = agents.get(aid, {})
                if (not has_run_label(agent.get("labels"), self.run_id)
                        or agent.get("status") not in ("idle", "completed")):
                    raise ValueError(f"reuse requires an idle worker from this run: {aid}")
                row["agent_id"] = aid
                self.save()  # A send with uncertain delivery must not be repeated.
                cmd_send(argparse.Namespace(agent_id=aid, brief_file=s["brief_file"]))
            else:
                aid = launch_worker(argparse.Namespace(run_id=self.run_id, **s))
            if not aid:
                raise ValueError(f"missing worker ID for {sid}")
            row.update(agent_id=aid, status="RUNNING", error="")
            self.save()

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

    def observe(self, sid, agent):
        row = self.steps[sid]
        status = agent.get("status")
        if agent.get("pendingPermissions"):
            row.update(status="NEEDS_INPUT", error="pending permissions")
            return
        if row["status"] == "NEEDS_INPUT":
            row["notified"] = False  # Permission resolved; a subsequent blocker is new.
        row.update(status="RUNNING", error="")
        if status in ("error", "closed"):
            text, error = failure_details(row["agent_id"])
            if row["resumes"] < 2 and NETWORK_ERROR.search(error):
                row["resumes"] += 1
                row["resume_at"] = time.time() + 5 * row["resumes"]
                return
            self.record_reply(sid, text)
            row.update(status="FAILED", error=(error or status)[:160])
        elif status in ("idle", "completed"):
            text = extract_reply(row["agent_id"], 60)
            self.record_reply(sid, text)
            ok, reason = matches_expected(text, sid, self.config[sid]["kind"])
            if ok:
                result = next(m[1] for line in clean_lines(text) if (m := STATUS_LINE_RE.match(line)))
                if result.lower().rstrip(".").strip() not in ("완료", "done", "통과", "pass"):
                    reason = result
            row.update(status="checking", error=reason)
        elif not agent or status == "failed":
            row.update(status="FAILED", error=status or "worker unavailable")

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
                    any(s["no_commit"] for s in specs), any(s["require_change"] for s in specs))
            for row in waiting:
                row.update(changed=changed, check_rc=rc, error=error or row["error"])
                if row["status"] != "FAILED":
                    row["status"] = "FAILED" if row["error"] else "DONE"

    def archive_passed(self, agents):
        for sid, row in self.steps.items():
            if (row["status"] != "DONE" or row["check_rc"] != 0 or row["archived"]
                    or self.config[sid]["keep"]):
                continue
            aid = row["agent_id"]
            agent = agents.get(aid, {})
            if (has_run_label(agent.get("labels"), self.run_id) and not agent.get("pendingPermissions")
                    and agent.get("status") in ("idle", "completed")):
                run_paseo("archive", aid, expect_json=False)
                row["archived"] = True
                self.save()

    def summary(self, rc):
        self.save()
        lines = []
        for sid, row in self.steps.items():
            status = "RUNNING" if row["status"] == "checking" else row["status"]
            if status == "DONE":
                lines.append(f"{sid} {status} {row['agent_id']} {self.config[sid]['kind']}")
            else:
                lines.append(f"{sid} {status} {row['agent_id']} {row['error'][:160]}")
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
            if all(r["status"] == "DONE" and (r["archived"] or self.config[sid]["keep"])
                   for sid, r in self.steps.items()):
                return self.summary(0)
            agents = agents_by_id()
            for sid, row in self.steps.items():
                if row["status"] in ("DONE", "FAILED", "checking"):
                    continue
                agent = agents.get(row["agent_id"], {})
                if agent:
                    info = run_paseo("inspect", "--json", row["agent_id"])
                    agent["pendingPermissions"] = (info.get("PendingPermissions")
                                                   or info.get("pendingPermissions"))
                if agent.get("pendingPermissions"):
                    row.pop("resume_at", None)
                if "resume_at" in row:
                    if time.time() < row["resume_at"]:
                        continue
                    brief = (f"[STEP_ID: {sid}] Connection dropped. Check git status/diff, "
                             "finish remaining work, and reply in the required format.")
                    del row["resume_at"]
                    self.save()
                    run_paseo("send", "--no-wait", row["agent_id"], "--", brief, expect_json=False)
                    continue
                self.observe(sid, agent)
            self.check_groups()
            self.save()
            self.archive_passed(agents)
            blocked = [r for r in rows if r["status"] in ("NEEDS_INPUT", "FAILED") and not r["notified"]]
            if blocked:
                for r in blocked:
                    r["notified"] = True
                return self.summary(1)
            if all(r["status"] in ("DONE", "FAILED") for r in rows):
                return self.summary(1 if any(r["status"] == "FAILED" for r in rows) else 0)
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return self.summary(124)
            delays = [r["resume_at"] - time.time() for r in rows if "resume_at" in r]
            time.sleep(max(0, min(3, remaining, *delays)))


def cmd_run_batch(args):
    try:
        with file_lock("batch-" + hashlib.sha256(str(args.state.resolve()).encode()).hexdigest()):
            batch = Batch(args)
            batch.dispatch()
            rc = batch.wait(args.timeout)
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

    def launch(self, step_id, title, provider, brief_file, mode=None, thinking=None):
        agent_id = launch_worker(argparse.Namespace(
            run_id=self.run_id, step_id=step_id, title=title, provider=provider,
            mode=mode, thinking=thinking, cwd=str(self.cwd), brief_file=brief_file))
        if not agent_id:
            raise RunError(f"missing worker ID for {step_id}")
        return agent_id

    def find_worker(self, tag):
        agents = agents_by_id()
        matches = [
            aid for aid, agent in agents.items()
            if step_matches(agent, self.run_id, tag)
        ]
        if len(matches) > 1:
            raise RunError(f"ambiguous workers for {tag}")
        if not matches:
            raise RunError(
                f"interrupted worker {tag}: labeled worker not found; refusing to relaunch")
        return matches[0]

    def start_worker_phase(self, step, row, phase, tag, title, provider, brief, kind,
                           mode=None, thinking=None):
        row["phase"] = phase
        row["labels"] = {"orche_run": self.run_id, "orche_step": tag}
        if phase == "review":
            row.update(review_done=False, review_agent_id="", review_reply="")
        else:
            row.update(fix_done=False, fix_agent_id="")
        self.save()
        brief_file = self.write_brief(tag, brief, kind=kind)
        agent_id = self.launch(tag, title, provider, brief_file, mode=mode, thinking=thinking)
        if phase == "review":
            row["review_agent_id"] = agent_id
        else:
            row["fix_agent_id"] = agent_id
        self.save()
        return agent_id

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
        lines.append(
            f"For tracked files run scoped `git diff {head or '<base>'} -- <files>`; "
            "read untracked files directly."
        )
        return "\n".join(lines)

    def wait_worker(self, agent_id, tag, timeout):
        deadline = time.monotonic() + timeout
        retries = 0
        while True:
            agents = agents_by_id()
            agent = agents.get(agent_id)
            if agent is not None:
                info = run_paseo("inspect", "--json", agent_id)
                pending = info.get("PendingPermissions") or info.get("pendingPermissions")
                if pending:
                    raise RunError(f"{tag} NEEDS_INPUT: pending permissions",
                                   code=1, status="NEEDS_INPUT")
            status = (agent or {}).get("status")
            if status in ("idle", "completed"):
                return status
            if status in ("error", "closed"):
                _, error = failure_details(agent_id)
                if retries < 2 and NETWORK_ERROR.search(error):
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        raise RunError(f"{tag} timeout after {timeout}s", code=124)
                    retries += 1
                    time.sleep(min(5 * retries, remaining))
                    if time.monotonic() >= deadline:
                        raise RunError(f"{tag} timeout after {timeout}s", code=124)
                    brief = (
                        f"[STEP_ID: {tag}] Connection dropped. Check git status/diff, "
                        "finish remaining work, and reply in the required format."
                    )
                    run_paseo("send", "--no-wait", agent_id, "--", brief, expect_json=False)
                    continue
                raise RunError(f"{tag} worker status: {error or status}")
            if status not in ACTIVE_STATUSES:
                raise RunError(f"{tag} worker status: {status or 'worker unavailable'}")
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise RunError(f"{tag} timeout after {timeout}s", code=124)
            time.sleep(min(3, remaining))

    def run_review(self, step, row):
        sid = step["step_id"]
        rev_id = f"{sid}-rev1"
        if row.get("review_done"):
            return row.get("review_reply", ""), row.get("review_status") == "needs-fix"
        if not row.get("review_agent_id"):
            row["review_agent_id"] = self.find_worker(rev_id)
            self.save()
        agent_id = row["review_agent_id"]
        self.wait_worker(agent_id, rev_id, step["timeout"])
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

    def start_rereview(self, step, row):
        sid = step["step_id"]
        rev2_id = f"{sid}-rev2"
        row["phase"] = "rereview"
        row["labels"] = {"orche_run": self.run_id, "orche_step": rev2_id}
        row.update(rereview_done=False, rereview_agent_id="", rereview_reply="")
        prev_id = row.get("review_agent_id") or ""
        agents = agents_by_id() if prev_id else {}
        prev_agent = agents.get(prev_id) or {}
        can_reuse = (
            bool(prev_id)
            and has_run_label(prev_agent.get("labels"), self.run_id)
            and prev_agent.get("status") in ("idle", "completed")
        )
        if can_reuse:
            brief_file = self.write_brief(rev2_id, self.rereview_brief(step, row), kind="review")
            row["rereview_agent_id"] = prev_id
            self.save()  # Persist before send so an uncertain delivery is not repeated.
            cmd_send(argparse.Namespace(agent_id=prev_id, brief_file=brief_file))
            return prev_id
        self.save()
        brief_file = self.write_brief(
            rev2_id,
            self.review_brief(step, row, prior_findings=row.get("review_reply", "")),
            kind="review",
        )
        agent_id = self.launch(
            rev2_id, f"[Orche] re-review {sid}", step["review_provider"], brief_file)
        row["rereview_agent_id"] = agent_id
        self.save()
        return agent_id

    def run_rereview(self, step, row):
        sid = step["step_id"]
        rev2_id = f"{sid}-rev2"
        if row.get("rereview_done"):
            return row.get("rereview_reply", ""), row.get("review_status") == "needs-fix"
        if not row.get("rereview_agent_id"):
            row["rereview_agent_id"] = self.find_worker(rev2_id)
            self.save()
        agent_id = row["rereview_agent_id"]
        prev_reply = row.get("review_reply", "")
        reused = bool(prev_reply) and agent_id == row.get("review_agent_id")
        reply = ""
        for attempt in range(6 if reused else 1):
            self.wait_worker(agent_id, rev2_id, step["timeout"])
            reply = extract_reply(agent_id, 60)
            if not reused or reply != prev_reply:
                break
            if attempt < 5:
                time.sleep(1)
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
        if not row.get("fix_agent_id"):
            row["fix_agent_id"] = self.find_worker(fix_id)
            self.save()
        agent_id = row["fix_agent_id"]
        self.wait_worker(agent_id, fix_id, step["timeout"])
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
            raise RunError(f"{sid} review file check failed (rc {check_rc}): {error}")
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
            raise RunError(f"{sid} file check failed (rc {check_rc}): {error}")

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
            raise RunError(f"{sid} file check failed (rc {check_rc}): {error}")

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
            if row["status"] == "pending":
                row.update(status="launching", phase="impl",
                           labels={"orche_run": self.run_id, "orche_step": sid},
                           error="")
                self.save()
                brief_file = self.write_brief(sid, step["brief"], kind="impl")
                agent_id = self.launch(
                    sid, step["title"], step["provider"], brief_file,
                    mode=step.get("mode"), thinking=step.get("thinking"))
                row.update(agent_id=agent_id, status="RUNNING")
                self.save()
            elif not row["agent_id"]:
                row.update(agent_id=self.find_worker(sid), status="RUNNING")
                self.save()
            status = self.wait_worker(row["agent_id"], sid, step["timeout"])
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
            run_paseo("send", "--no-wait", agent_id, "--", text, expect_json=False)
        except SystemExit as exc:
            self.state["notify_error"] = f"notify failed ({exc.code})"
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
            except SystemExit as exc:
                row["status"] = "FAILED"
                row["error"] = f"paseo call failed (exit {exc.code})"[:300]
                self.save()
                if row.get("review_agent_id") and row.get("review_done") and not row.get("rereview_done"):
                    archive_quietly(row["review_agent_id"])
                lines.append(f"{sid} FAILED: {row['error']}")
                rc = exc.code if isinstance(exc.code, int) and exc.code else 1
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
    except (OSError, ValueError, KeyError, TypeError) as exc:
        sys.stderr.write(f"run: {exc}\n")
        sys.exit(2)
    sys.exit(rc)


def main():
    parser = argparse.ArgumentParser(description="Compact Paseo CLI helper for orche.")
    sub = parser.add_subparsers(dest="cmd", required=True)

    sub.add_parser("profiles").set_defaults(func=cmd_profiles)
    sub.add_parser("usage").set_defaults(func=cmd_usage)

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
    p_rep.set_defaults(func=cmd_reply)

    p_snap = sub.add_parser("snapshot")
    p_snap.add_argument("snap_file")
    p_snap.set_defaults(func=cmd_snapshot)

    p_chk = sub.add_parser("check-files")
    p_chk.add_argument("--snapshot", required=True)
    p_chk.add_argument("--allow", nargs="*", default=[])
    p_chk.add_argument("--require-change", action="store_true")
    p_chk.add_argument("--no-commit", action="store_true")
    p_chk.set_defaults(func=cmd_check_files)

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
    lock.set_defaults(func=cmd_lock)

    batch = sub.add_parser("run-batch")
    batch.add_argument("--run-id", required=True)
    batch.add_argument("--spec", type=Path, required=True)
    batch.add_argument("--state", type=Path, required=True)
    batch.add_argument("--timeout", type=int, default=540)
    batch.set_defaults(func=cmd_run_batch)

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
    p_run.set_defaults(func=cmd_run)

    args = parser.parse_args()
    args.func(args)


if __name__ == "__main__":
    main()
