"""Parallel worktree runs and their merge and cleanup commands."""

import datetime
import hashlib
import json
import os
from pathlib import Path
import re
import secrets
import sys
import tempfile
import time

from . import runtime as rt
from .git_checks import GitError
from .platform_compat import atomic_write_json, is_locked
from .profiles import ProfileError


class ParallelRun:
    def __init__(self, plan_path, state_path, run_id=None, max_parallel=None, timeout=None):
        self.plan_path = Path(plan_path).resolve()
        self.state_path = Path(state_path).resolve()
        try:
            raw = self.plan_path.read_bytes()
        except OSError as exc:
            raise orch.RunError(f"cannot read plan: {exc}", code=2)
        self.plan_digest = hashlib.sha256(raw).hexdigest()
        try:
            plan = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise orch.RunError(f"invalid plan JSON: {exc}", code=2)
        if not isinstance(plan, dict):
            raise orch.RunError("plan must be a JSON object", code=2)

        cwd = plan.get("cwd")
        if not isinstance(cwd, str) or not cwd.strip():
            raise orch.RunError("plan requires cwd", code=2)
        self.cwd = Path(cwd).resolve()
        if not self.cwd.is_dir():
            raise orch.RunError(f"cwd does not exist: {self.cwd}", code=2)
        if not orch.in_git_repo(cwd=self.cwd):
            raise orch.RunError("run-parallel requires a Git repository", code=2)
        self.repo_root = Path(orch.git_root(cwd=self.cwd))

        default_mp = orch.worktrees.DEFAULT_MAX_PARALLEL if orch.worktrees is not None else 3
        mp = max_parallel if max_parallel is not None else plan.get("max_parallel", default_mp)
        if not isinstance(mp, int) or isinstance(mp, bool) or mp < 1:
            raise orch.RunError("max_parallel must be an integer >= 1", code=2)
        self.max_parallel = mp

        self.branch_prefix = plan.get("branch_prefix") or "liteorche"
        if not isinstance(self.branch_prefix, str) or not self.branch_prefix.strip():
            raise orch.RunError("branch_prefix must be a non-empty string", code=2)
        wt_root = plan.get("worktree_root")
        self.worktree_root = Path(wt_root).resolve() if wt_root else None

        self.default_timeout = timeout
        if timeout is not None and (not isinstance(timeout, int) or isinstance(timeout, bool) or timeout <= 0):
            raise orch.RunError("timeout must be a positive integer", code=2)

        steps = plan.get("steps")
        if not isinstance(steps, list) or not steps:
            raise orch.RunError("plan requires non-empty steps[]", code=2)
        self.steps = []
        seen = set()
        for index, raw_step in enumerate(steps):
            if not isinstance(raw_step, dict):
                raise orch.RunError(f"step {index} must be an object", code=2)
            if "depends_on" in raw_step and raw_step["depends_on"] is not None:
                raise orch.RunError("depends_on is not supported", code=2)
            sid = raw_step.get("step_id")
            if not isinstance(sid, str) or not sid.strip() or sid in seen:
                raise orch.RunError(f"invalid or duplicate step_id at index {index}", code=2)
            seen.add(sid)
            step = dict(raw_step)
            for key in ("title", "provider", "brief"):
                if not isinstance(step.get(key), str) or not step[key].strip():
                    raise orch.RunError(f"step {sid}: invalid {key}", code=2)
            allow = step.get("allow")
            if allow is None:
                raise orch.RunError(f"step {sid}: allow is required; use [] to forbid changes", code=2)
            if not isinstance(allow, list) or not all(isinstance(p, str) and p for p in allow):
                raise orch.RunError(f"step {sid}: allow must be a list of paths", code=2)
            step["allow"] = allow
            for key in ("thinking", "mode"):
                if step.get(key) is not None and not isinstance(step[key], str):
                    raise orch.RunError(f"step {sid}: {key} must be a string", code=2)
            step_timeout = step.get("timeout", timeout if timeout is not None else 540)
            if not isinstance(step_timeout, int) or isinstance(step_timeout, bool) or step_timeout <= 0:
                raise orch.RunError(f"step {sid}: timeout must be a positive integer", code=2)
            setup_cmd = step.get("setup_cmd")
            if setup_cmd is not None:
                if isinstance(setup_cmd, str):
                    if not setup_cmd.strip():
                        raise orch.RunError(f"step {sid}: setup_cmd must not be empty", code=2)
                elif isinstance(setup_cmd, list) and setup_cmd and all(
                    isinstance(x, str) and x for x in setup_cmd
                ):
                    pass
                else:
                    raise orch.RunError(f"step {sid}: setup_cmd must be a string or list", code=2)
            step["setup_cmd"] = setup_cmd
            env = step.get("env")
            if env is not None and not isinstance(env, dict):
                raise orch.RunError(f"step {sid}: env must be an object", code=2)
            step["env"] = env
            if "no_commit" in step:
                if not isinstance(step["no_commit"], bool):
                    raise orch.RunError(f"step {sid}: no_commit must be boolean", code=2)
            else:
                step["no_commit"] = True
            self.steps.append(step)

        if self.state_path.exists():
            try:
                self.state = json.loads(self.state_path.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError) as exc:
                raise orch.RunError(f"invalid state: {exc}", code=2)
            if self.state.get("plan_sha256") and self.state["plan_sha256"] != self.plan_digest:
                raise orch.RunError("state belongs to a different plan", code=2)
            if run_id and self.state.get("run_id") != run_id:
                raise orch.RunError("state belongs to a different run", code=2)
            if not isinstance(self.state.get("steps"), dict):
                raise orch.RunError("invalid state steps", code=2)
            self.run_id = self.state.get("run_id") or run_id
            if not self.run_id:
                raise orch.RunError("state has no run_id", code=2)
            self.base_sha = self.state.get("base_sha") or ""
            if not self.base_sha:
                raise orch.RunError("state has no base_sha", code=2)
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
            self.base_sha = orch.git_head(cwd=self.repo_root)
            if not self.base_sha:
                raise orch.RunError("cannot resolve git HEAD (base_sha)", code=2)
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
        orch.atomic_write(self.state_path, json.dumps(self.state, ensure_ascii=False, indent=2))

    def _planned_branch(self, step_id):
        safe_run = re.sub(r"[^A-Za-z0-9._-]+", "-", self.run_id).strip("-") or "run"
        safe_step = re.sub(r"[^A-Za-z0-9._-]+", "-", step_id).strip("-") or "step"
        return f"{self.branch_prefix}/{safe_run}/{safe_step}"

    def dry_run(self, *, out=None, emit=None):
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
        text = orch.cap_output("\n".join(lines), orch.OUTPUT_LIMIT)
        sink = out if out is not None else emit
        if sink is not None:
            orch._emit(sink, text)
        return text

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
            / f"orche-{orch.safe_key(self.run_id)}-{orch.safe_key(step_id)}.brief.txt"
        )
        orch.atomic_write(path, text + "\n")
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
                read_only=step.get('read_only', False),
                mode=step.get("mode"),
                thinking=step.get("thinking"),
            )
            prompt = self._write_brief(sid, step["brief"]).read_text(encoding="utf-8")
            orch.dispatch(self.run_id, spec, prompt, row, self.save, key="agent_id", phase="impl", env=env)
        except GitError as exc:
            row.update(status="FAILED", error=str(exc)[:300])
            self.save()
            raise
        except (wt.WorktreeError, ProfileError, OSError, ValueError,
                KeyError, TypeError) as exc:
            row.update(status="FAILED", error=str(exc)[:300])
            self.save()

    def _observe_step(self, step, row):
        sid = step["step_id"]
        try:
            store = orch.recover(self.run_id, row)
            state = orch.current(store, row)
        except (OSError, ValueError, KeyError) as exc:
            row.update(status="FAILED", error=str(exc)[:300])
            self.save()
            return
        status = state["status"]
        if status in orch.INPUT:
            row.update(status="NEEDS_INPUT", error=orch.permission_summary(store, state))
            self.save()
        elif status == rt.COMPLETED:
            agent_id = row.get("agent_id") or row.get("worker_id")
            text = orch.extract_reply(agent_id, 60)
            row["reply_summary"] = "\n".join(text.splitlines()[:8])[:800]
            ok, reason = orch.matches_expected(text, sid, "impl")
            if ok:
                token = next(
                    (m[1] for line in orch.clean_lines(text) if (m := orch.STATUS_LINE_RE.match(line))), ""
                ).lower().rstrip(".").strip()
                if token in ("완료", "done"):
                    try:
                        _, rc, error = orch.check_files(
                            {'git': True, 'head': self.base_sha}, step['allow'],
                            step['no_commit'], False, cwd=row['worktree_path'],
                            env=step.get('env'))
                    except GitError as exc:
                        row.update(status='FAILED', error=str(exc)[:300])
                        self.save()
                        raise
                    row.update(status='FAILED' if rc else 'DONE', error=error)
                    row["archived"], _ = orch.archive_quietly(agent_id)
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
            store = orch.recover(self.run_id, row)
            deadline = time.monotonic() + 3
            while is_locked(store.lock_path) and time.monotonic() < deadline:
                time.sleep(.05)
            status = orch.current(store, row)['status']
            # RETRY_WITH_APPROVAL is published after the child exits, before unlock.
            return status in rt.TERMINAL_STATES and not is_locked(store.lock_path)
        except (OSError, ValueError, KeyError):
            return False

    def execute(self, timeout=None, *, out=None, emit=None):
        wt = orch._require_worktrees()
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
                    orch.cancel_worker(orch.recover(self.run_id, row))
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
                    try:
                        if by_id[sid].get('no_commit', True):
                            head = orch.git_head(cwd=root)
                            if head != self.base_sha:
                                rows[sid].update(status='FAILED', error='UNEXPECTED_COMMIT')
                                continue
                        allowed = {os.path.relpath(os.path.join(root, p), root)
                                   for p in by_id[sid]['allow']}
                        paths = (set(snapshot_info['changed_files'])
                                 | orch.staged_entries(cwd=root).keys())
                    except GitError as exc:
                        rows[sid].update(status='FAILED', error=str(exc)[:300])
                        self.save()
                        raise
                    outside = sorted(p for p in paths if os.path.normpath(p) not in allowed)
                    if outside:
                        rows[sid].update(status='FAILED', error='UNEXPECTED: ' + ', '.join(outside))
                if merged:
                    prediction['worktrees'].update({sid: saved[sid] for sid in merged})
                    del self.state['merged_snapshots']
                self.state['prediction'] = prediction
            except GitError:
                self.save()
                raise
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
            if row['status'] == 'FAILED' and row.get('worktree_path'):
                lines.append(f"Inspect failed worktree: {row['worktree_path']}. "
                             f"Preview cleanup: clean --state {self.state_path} --step {sid}. "
                             "Add --approve to remove it; --force discards unmerged changes.")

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
        text = orch.cap_output(
            "\n".join(lines), orch.OUTPUT_LIMIT,
            self.state_path.with_name(self.state_path.name + ".log"),
        )
        sink = out if out is not None else emit
        orch._emit(sink, text)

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
        raise orch.RunError(f"cannot read state: {exc}", code=2)
    if not isinstance(state, dict) or not state.get("repo_root"):
        raise orch.RunError("invalid parallel run state (missing repo_root)", code=2)
    return path, state


def _parallel_lock(path):
    return orch.file_lock('run-parallel-' + hashlib.sha256(str(path.resolve()).encode()).hexdigest())


def cmd_run_parallel(args):
    try:
        if args.dry_run:
            text = ParallelRun(args.plan, args.state, args.run_id,
                               args.max_parallel, args.timeout).dry_run()
            if isinstance(text, str):
                sys.stdout.write(text + "\n")
            return
        with _parallel_lock(args.state):
            run = ParallelRun(args.plan, args.state, args.run_id, args.max_parallel, args.timeout)
            rc = run.execute(args.timeout, out=sys.stdout)
    except orch.RunError as exc:
        sys.stderr.write(f"run-parallel: {exc}\n")
        sys.exit(exc.code)
    except GitError as exc:
        sys.stderr.write(f"{exc}\n")
        sys.exit(1)
    except (OSError, ValueError, KeyError, TypeError, ProfileError) as exc:
        sys.stderr.write(f"run-parallel: {exc}\n")
        sys.exit(2)
    sys.exit(rc)


def cmd_merge(args):
    try:
        wt = orch._require_worktrees()
        with _parallel_lock(args.state):
            state_path, state = _load_parallel_state(args.state)
            result = wt.merge_worktrees(
                Path(state['repo_root']), state, approve=args.approve, commit=args.commit,
                step_ids=args.step, save=lambda: atomic_write_json(state_path, state),
            )
            if result.get('merged_steps'):
                orch.atomic_write(state_path, json.dumps(state, ensure_ascii=False, indent=2))
        sys.stdout.write(orch.cap_output(json.dumps(result, ensure_ascii=False, indent=2)) + "\n")
        if isinstance(result, dict) and result.get("ok") is False:
            sys.exit(1)
    except orch.RunError as exc:
        sys.stderr.write(f"merge: {exc}\n")
        sys.exit(exc.code)
    except GitError as exc:
        sys.stderr.write(f"{exc}\n")
        sys.exit(1)
    except (OSError, ValueError, KeyError, TypeError, RuntimeError) as exc:
        sys.stderr.write(f"merge: {exc}\n")
        sys.exit(2)


def cmd_clean(args):
    try:
        wt = orch._require_worktrees()
        with _parallel_lock(args.state):
            state_path, state = _load_parallel_state(args.state)
            result = wt.clean_worktrees(
                Path(state['repo_root']), state, approve=args.approve, force=args.force,
                step_ids=args.step, save=lambda: atomic_write_json(state_path, state),
            )
            if result.get('cleaned'):
                state['last_clean'] = result
                orch.atomic_write(state_path, json.dumps(state, ensure_ascii=False, indent=2))
        sys.stdout.write(orch.cap_output(json.dumps(result, ensure_ascii=False, indent=2)) + "\n")
        if isinstance(result, dict) and result.get("ok") is False:
            sys.exit(1)
    except orch.RunError as exc:
        sys.stderr.write(f"clean: {exc}\n")
        sys.exit(exc.code)
    except GitError as exc:
        sys.stderr.write(f"{exc}\n")
        sys.exit(1)
    except (OSError, ValueError, KeyError, TypeError, RuntimeError) as exc:
        sys.stderr.write(f"clean: {exc}\n")
        sys.exit(2)


# Import after definitions because orchestration re-exports this module's commands.
from . import orchestration as orch

