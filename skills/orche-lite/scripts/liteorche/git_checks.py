"""Git snapshots and change-scope checks."""

import hashlib
import json
import os
import subprocess
import sys

from .platform_compat import clean_env, resolve_safe_executable


class GitError(RuntimeError):
    def __init__(self, message, returncode=None):
        super().__init__(message)
        self.returncode = returncode


def git(*args, check=True, cwd=None, env=None):
    work_cwd = os.getcwd() if cwd is None else os.fspath(cwd)
    executable = resolve_safe_executable("git", cwd=work_cwd)
    res = subprocess.run(
        [executable, "-c", "core.quotepath=false", *args], capture_output=True,
        cwd=work_cwd, env=clean_env(overrides=env),
        encoding="utf-8", errors="replace"
    )
    if check and res.returncode != 0:
        raise GitError(f"git {' '.join(args)} failed: {res.stderr.strip()}",
                       returncode=res.returncode)
    return res


def in_git_repo(cwd=None, env=None):
    res = git("rev-parse", "--is-inside-work-tree", check=False, cwd=cwd, env=env)
    return res.returncode == 0 and res.stdout.strip() == "true"


def git_head(cwd=None, env=None):
    res = git("rev-parse", "--verify", "-q", "HEAD", check=False, cwd=cwd, env=env)
    return res.stdout.strip() if res.returncode == 0 else ""


def git_status_paths(cwd=None, env=None):
    out = git("status", "--porcelain", "-z", "-uall", cwd=cwd, env=env).stdout.split("\0")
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


def staged_entries(cwd=None, env=None):
    fields = git('diff', '--cached', '--raw', '--no-renames', '--no-abbrev', '-z',
                 cwd=cwd, env=env).stdout.split('\0')
    return {os.path.normpath(path): entry for entry, path in zip(fields[::2], fields[1::2])}


def path_state(root, rel):
    p = os.path.join(root, rel)
    if os.path.islink(p):
        return "SYMLINK:" + os.readlink(p)
    if os.path.isdir(p):
        return "DIR"
    if not os.path.exists(p):
        return "DELETED"
    mode = os.stat(p).st_mode & 0o777
    h = hashlib.sha256()
    with open(p, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return f"{mode:o}:{h.hexdigest()}"


def git_root(cwd=None, env=None):
    return os.path.realpath(git("rev-parse", "--show-toplevel", cwd=cwd, env=env).stdout.strip())


def snapshot(cwd=None, env=None):
    if not in_git_repo(cwd=cwd, env=env):
        snap = {"git": False}
    else:
        root = git_root(cwd=cwd, env=env)
        snap = {
            "git": True,
            "head": git_head(cwd=cwd, env=env),
            "index": staged_entries(cwd=cwd, env=env),
            "files": {p: path_state(root, p)
                      for p in sorted(git_status_paths(cwd=cwd, env=env))},
        }
    return snap


def cmd_snapshot(args, cwd=None, env=None):
    try:
        snap = snapshot(cwd=cwd, env=env)
    except GitError as exc:
        sys.stderr.write(f"{exc}\n")
        sys.exit(1)
    with open(args.snap_file, "w", encoding="utf-8") as f:
        json.dump(snap, f, ensure_ascii=False)


def committed_paths(old, new, cwd=None, env=None):
    if not new or old == new:
        return set()
    if not old:
        old = git("hash-object", "-t", "tree", os.devnull, cwd=cwd, env=env).stdout.strip()
    out = git("diff", "--name-only", "-z", "--no-renames", old, new,
              cwd=cwd, env=env).stdout
    return {os.path.normpath(p) for p in out.split("\0") if p}


def check_files(snap, allow, no_commit, require_change, saved_state=None, cwd=None, env=None):
    if not snap.get("git"):
        return [], 0, ""
    root = git_root(cwd=cwd, env=env)
    work_cwd = os.path.realpath(os.getcwd() if cwd is None else os.fspath(cwd))
    allowed = {os.path.normpath(os.path.relpath(os.path.join(work_cwd, p), root)) for p in allow}
    before = snap.get("files", {})
    old, new = snap.get("head", ""), git_head(cwd=cwd, env=env)
    if no_commit and old != new:
        return [], 5, "UNEXPECTED_COMMIT"
    changed = committed_paths(old, new, cwd=cwd, env=env)
    old_index, index = snap.get('index', {}), staged_entries(cwd=cwd, env=env)
    staged = {p for p in old_index.keys() | index.keys() if old_index.get(p) != index.get(p)}
    changed.update(staged)
    for p in git_status_paths(cwd=cwd, env=env) | set(before):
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


def cmd_check_files(args, cwd=None, env=None):
    with open(args.snapshot, encoding="utf-8") as f:
        snap = json.load(f)
    try:
        changed, rc, error = check_files(
            snap, args.allow, args.no_commit, args.require_change, cwd=cwd, env=env)
    except GitError as exc:
        sys.stderr.write(f"{exc}\n")
        sys.exit(1)
    if not snap.get("git"):
        sys.stdout.write("CHANGED: skipped (non-git)\n")
    elif rc != 5:
        sys.stdout.write("CHANGED: " + (", ".join(changed) if changed else "none") + "\n")
    if rc:
        sys.stderr.write(error + "\n")
        sys.exit(rc)
