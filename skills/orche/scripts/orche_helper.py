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
                        and entry.name.endswith((".json", ".txt"))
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
        for sid, row in self.steps.items():
            status = "RUNNING" if row["status"] == "checking" else row["status"]
            print(sid, status, row["agent_id"], row["error"][:160])
            if row["reply_summary"]:
                print(row["reply_summary"])
            if row["reply_file"]:
                print("REPLY:", row["reply_file"])
        for cwd, members in self.groups.items():
            row = next((self.steps[s] for s in members if self.steps[s]["check_rc"] is not None), None)
            if row is not None:
                print("CHANGED:", cwd, ", ".join(row["changed"]) or "none", "rc:", row["check_rc"])
        if self.state["batch_index"] >= 3 and all(r["status"] in ("DONE", "FAILED") for r in self.steps.values()):
            print("HANDOFF_RECOMMENDED: completed 3+ batches; handoff at this boundary.")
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

    args = parser.parse_args()
    args.func(args)


if __name__ == "__main__":
    main()
