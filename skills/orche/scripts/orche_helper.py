#!/usr/bin/env python3
"""Compact Paseo CLI helper for the orche coordinator skill."""

import argparse
import datetime
import hashlib
import json
import os
import re
import secrets
import shutil
import subprocess
import sys
import tempfile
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


def cmd_launch(args):
    cmd = ["run", "--no-wait", "-q", "--label", f"orche_run={args.run_id}",
           "--title", args.title, "--provider", args.provider]
    for name in ("mode", "thinking", "cwd"):
        value = getattr(args, name)
        if value:
            cmd.extend([f"--{name}", value])
    brief = args.brief_file.read_text(encoding="utf-8")
    print(run_paseo(*cmd, "--", brief, expect_json=False).strip())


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


def pick_reply(items):
    """Last assistant_message block after the last user message ('' if none)."""
    last_user = max(
        (i for i, it in enumerate(items) if it.get("type") in USER_TYPES), default=-1
    )
    out = []
    for item in reversed(items[last_user + 1 :]):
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


def cmd_snapshot(args):
    if not in_git_repo():
        snap = {"git": False}
    else:
        root = git_root()
        snap = {
            "git": True,
            "head": git_head(),
            "files": {p: path_state(root, p) for p in sorted(git_status_paths())},
        }
    with open(args.snap_file, "w", encoding="utf-8") as f:
        json.dump(snap, f, ensure_ascii=False)


def committed_paths(old, new):
    if not new or old == new:
        return set()
    if not old:
        old = git("hash-object", "-t", "tree", os.devnull).stdout.strip()
    out = git("diff", "--name-only", "-z", "--no-renames", old, new).stdout
    return {os.path.normpath(p) for p in out.split("\0") if p}


def cmd_check_files(args):
    with open(args.snapshot, encoding="utf-8") as f:
        snap = json.load(f)
    if not snap.get("git"):
        print("CHANGED: skipped (non-git)")
        return
    root = git_root()
    cwd = os.path.realpath(os.getcwd())
    allowed = {os.path.normpath(os.path.relpath(os.path.join(cwd, p), root)) for p in args.allow}
    before = snap.get("files", {})
    old, new = snap.get("head", ""), git_head()
    if args.no_commit and old != new:
        sys.stderr.write("UNEXPECTED_COMMIT\n")
        sys.exit(5)
    changed = committed_paths(old, new)
    for p in git_status_paths() | set(before):
        if path_state(root, p) != before.get(p):
            changed.add(p)
    changed = sorted(changed)
    print("CHANGED:", ", ".join(changed) if changed else "none")
    unexpected = [p for p in changed if p not in allowed]
    if unexpected:
        sys.stderr.write("UNEXPECTED: " + ", ".join(unexpected) + "\n")
        sys.exit(3)
    if args.require_change and not allowed & set(changed):
        sys.stderr.write("NO_ALLOWED_CHANGE\n")
        sys.exit(4)


def has_run_label(labels, run_id):
    if isinstance(labels, dict):
        return labels.get("orche_run") == run_id
    if isinstance(labels, list):
        return f"orche_run={run_id}" in labels
    return False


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
        if a.get("status") != "idle":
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


def main():
    parser = argparse.ArgumentParser(description="Compact Paseo CLI helper for orche.")
    sub = parser.add_subparsers(dest="cmd", required=True)

    sub.add_parser("profiles").set_defaults(func=cmd_profiles)
    sub.add_parser("usage").set_defaults(func=cmd_usage)

    sub.add_parser("run-id").set_defaults(func=cmd_run_id)

    launch = sub.add_parser("launch")
    for name in ("run-id", "title", "provider"):
        launch.add_argument(f"--{name}", required=True)
    for name in ("mode", "thinking", "cwd"):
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

    p_cln = sub.add_parser("cleanup")
    p_cln.add_argument("run_id")
    p_cln.set_defaults(func=cmd_cleanup)

    args = parser.parse_args()
    args.func(args)


if __name__ == "__main__":
    main()
