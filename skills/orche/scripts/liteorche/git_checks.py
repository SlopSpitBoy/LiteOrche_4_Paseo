"""Git snapshots and change-scope checks."""

import hashlib
import json
import os
import subprocess
import sys

from .platform_compat import resolve_safe_executable


def git(*args, check=True):
    executable = resolve_safe_executable("git", cwd=os.getcwd())
    res = subprocess.run(
        [executable, "-c", "core.quotepath=false", *args], capture_output=True,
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


def staged_entries():
    fields = git('diff', '--cached', '--raw', '--no-renames', '--no-abbrev', '-z').stdout.split('\0')
    return {os.path.normpath(path): entry for entry, path in zip(fields[::2], fields[1::2])}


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
            "index": staged_entries(),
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
    old_index, index = snap.get('index', {}), staged_entries()
    staged = {p for p in old_index.keys() | index.keys() if old_index.get(p) != index.get(p)}
    changed.update(staged)
    for p in git_status_paths() | set(before):
        if path_state(root, p) != before.get(p):
            changed.add(p)
    if saved_state:
        path, content = saved_state
        if path.is_relative_to(root) and content is not None and path.read_bytes() == content.encode('utf-8'):
            rel = str(path.relative_to(root))
            if rel not in staged:
                changed.discard(rel)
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
