"""Parallel worktree runs and their merge and cleanup commands."""

import datetime
import hashlib
import json
import os
from pathlib import Path
import re
import secrets
import subprocess
import sys
import tempfile
import time

from . import runtime as rt
from .git_checks import GitError
from .platform_compat import (atomic_write_json, clean_env, env_value, is_locked, merge_env,
                              redact, run_process_group, secret_values)
from .profiles import ProfileError


SETUP_OUTPUT = re.compile(r"Setup failed \((-?\d+)\): (.*)", re.DOTALL)


class ParallelRun:
    def __init__(self, plan_path, state_path, run_id=None, max_parallel=None, timeout=None,
                 *, home=None, env=None, process_env=None):
        self.home = home
        self.env = env
        self.process_env = process_env
        # Identity unless the caller's output must hide secrets; applied before shortening.
        self.scrub = lambda text, mask_trailing=False, reason=False: text
        self.reason_scrub = lambda sid, row, value: value
        self.state_path = Path(state_path).resolve()
        if isinstance(plan_path, dict):
            self.plan_path = None
            plan = plan_path
            try:
                raw = json.dumps(plan, ensure_ascii=False, sort_keys=True,
                                 separators=(',', ':')).encode('utf-8')
            except (TypeError, ValueError) as exc:
                raise orch.RunError(f"invalid plan JSON: {exc}", code=2)
        else:
            self.plan_path = Path(plan_path).resolve()
            try:
                raw = self.plan_path.read_bytes()
            except OSError as exc:
                raise orch.RunError(f"cannot read plan: {exc}", code=2)
            try:
                plan = json.loads(raw.decode("utf-8"))
            except (UnicodeDecodeError, json.JSONDecodeError) as exc:
                raise orch.RunError(f"invalid plan JSON: {exc}", code=2)
        if not isinstance(plan, dict):
            raise orch.RunError("plan must be a JSON object", code=2)
        self.plan_digest = hashlib.sha256(raw).hexdigest()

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
        if wt_root:
            self.worktree_root = Path(wt_root).resolve()
        elif home is not None:
            self.worktree_root = rt.runtime_root(home=home, env=env).resolve() / "worktrees"
        elif env is not None and env_value(env, "LITEORCHE_HOME"):
            self.worktree_root = rt.runtime_root(env=env).resolve() / "worktrees"
        else:
            self.worktree_root = None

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
            verify_cmd = step.get("verify_cmd")
            if verify_cmd is not None:
                if isinstance(verify_cmd, str):
                    if not verify_cmd.strip():
                        raise orch.RunError(
                            f"step {sid}: verify_cmd must not be empty", code=2)
                elif isinstance(verify_cmd, list) and verify_cmd and all(
                    isinstance(x, str) and x for x in verify_cmd
                ):
                    pass
                else:
                    raise orch.RunError(
                        f"step {sid}: verify_cmd must be a string or list", code=2)
            step["verify_cmd"] = verify_cmd
            env = step.get("env")
            if env is not None:
                if not isinstance(env, dict):
                    raise orch.RunError(f"step {sid}: env must be an object", code=2)
                for key, value in env.items():
                    if not isinstance(value, str):
                        raise orch.RunError(
                            f"step {sid}: Unsafe environment key or value: {key!r}",
                            code=2)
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
            for row in self.state["steps"].values():
                for key, value in self._new_row().items():
                    row.setdefault(key, value)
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
        self._step_errors = {}
        self._step_changes = {}
        self.last_output = ""
        self.failure_detail = ""

    @staticmethod
    def _new_row():
        return {
            "status": "pending",
            "agent_id": "",
            "worker_id": "",
            "attempt_id": "",
            "impl_worker_id": "",
            "impl_attempt_id": "",
            "worktree_path": "",
            "branch": "",
            "setup_done": False,
            "reply_summary": "",
            "verify_rc": None,
            "verify_output": "",
            "verify_started": False,
            "archived": False,
            "error": "",
        }

    def _rt_kwargs(self):
        opts = {}
        if self.home is not None:
            opts['home'] = self.home
        if self.env is not None:
            opts['env'] = self.env
        return opts

    def _dispatch_kwargs(self):
        opts = {}
        if self.home is not None:
            opts['home'] = self.home
        if self.env is not None:
            opts['runtime_env'] = self.env
        return opts

    def _child_env(self, step_env=None):
        if self.process_env is None:
            return step_env
        return merge_env(self.process_env, step_env)

    def _run_setup(self, wt, wt_info, setup_cmd, env, timeout):
        if self.process_env is None:
            return wt.run_setup(wt_info, setup_cmd, env=env, timeout=timeout)
        injected = wt.build_worktree_env(wt_info)
        extra = {key: value for key, value in (env or {}).items() if key not in injected}
        overrides = merge_env(self.process_env, wt.build_worktree_env(wt_info, extra))
        variables = clean_env(overrides=overrides)
        try:
            result = run_process_group(setup_cmd, cwd=wt_info['path'], env=variables,
                                       timeout=timeout, combine_output=True)
        except subprocess.TimeoutExpired as exc:
            raise wt.WorktreeError(f'Setup timed out after {timeout}s') from exc
        except (OSError, ValueError) as exc:
            raise wt.WorktreeError(f'Setup failed: {exc}') from exc
        if result.returncode:
            raise wt.WorktreeError(f'Setup failed ({result.returncode}): {result.stdout}')
        return {'ran': True, 'returncode': 0, 'output': result.stdout}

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
            "STEP | PROFILE | BRANCH | SETUP | VERIFY",
        ]
        for step in self.steps:
            profile = step["provider"]
            if step.get("thinking"):
                profile += f" ({step['thinking']})"
            setup = step.get("setup_cmd")
            if isinstance(setup, list):
                setup = " ".join(setup)
            verify = step.get("verify_cmd")
            if isinstance(verify, list):
                verify = " ".join(verify)
            lines.append(" | ".join([
                step["step_id"],
                profile,
                self._planned_branch(step["step_id"]),
                setup or "-",
                verify or ("-" if step.get("read_only") else "none (unverified)"),
            ]))
        text = orch.cap_output(self.scrub("\n".join(lines)), orch.OUTPUT_LIMIT)
        sink = out if out is not None else emit
        if sink is not None:
            orch._emit(sink, text)
        return text

    def _write_brief(self, step_id, brief, *, has_verify=False):
        text = brief.strip()
        if "[STEP_ID:" not in text:
            text = f"[STEP_ID: {step_id}]\n{text}"
        if not ("Verification: pass | fail | skipped" in text or "검증: 통과" in text):
            text += (
                f"\n\nReply in <= 8 lines using exactly one ID and one status line:\n"
                f"ID: {step_id}\nStatus: done | blocked\nChanged: <files>\n"
                "Verification: pass | fail | skipped\nChecks: <one line>\nNotes: <blocker or none>"
            )
        if has_verify:
            text += "\n\n" + orch.VERIFY_NOTE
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
                core_home = (rt.ScopedHome(self.home, self.env)
                             if self.process_env is not None and self.env is not None
                             else self.home)
                wt_info = wt.create_worktree(
                    self.repo_root,
                    self.run_id,
                    sid,
                    self.base_sha,
                    worktree_root=self.worktree_root,
                    branch_prefix=self.branch_prefix,
                    home=core_home,
                )
                self.state["worktrees"].append(wt_info)
                row["worktree_path"] = str(wt_info.get("path", ""))
                row["branch"] = str(wt_info.get("branch", ""))
                self.save()
            env = wt.build_worktree_env(wt_info, step.get("env"))
            if step.get("setup_cmd") is not None and not row.get("setup_done"):
                setup_res = self._run_setup(
                    wt, wt_info, step["setup_cmd"], env, step["timeout"]
                )
                if isinstance(setup_res, dict) and (
                    setup_res.get("ok") is False or setup_res.get("returncode", 0) != 0
                ):
                    msg = setup_res.get("error") or setup_res.get("stderr") or "setup_cmd failed"
                    msg = str(msg)
                    self._step_errors[sid] = msg
                    row.update(status="FAILED", error=self.scrub(msg, reason=True)[:300])
                    self.save()
                    return
                row["setup_done"] = True
                self.save()
            spec = dict(
                step_id=sid,
                title=step["title"], allow=step["allow"],
                provider=step["provider"],
                cwd=str(wt_info["path"]),
                read_only=step.get('read_only', False),
                mode=step.get("mode"),
                thinking=step.get("thinking"),
            )
            prompt = self._write_brief(
                sid, step["brief"],
                has_verify=step.get("verify_cmd") is not None).read_text(encoding="utf-8")
            orch.dispatch(self.run_id, spec, prompt, row, self.save, key="agent_id",
                          phase="impl", env=self._child_env(env), **self._dispatch_kwargs())
        except GitError as exc:
            msg = str(exc)
            self._step_errors[sid] = msg
            row.update(status="FAILED", error=self.scrub(msg, reason=True)[:300])
            self.save()
            raise
        except (wt.WorktreeError, ProfileError, OSError, ValueError,
                KeyError, TypeError) as exc:
            msg = str(exc)
            self._step_errors[sid] = msg
            row.update(status="FAILED", error=self.scrub(msg, reason=True)[:300])
            self.save()

    def _verify_secrets(self, step):
        forms = set()
        for env in (step.get('env'), self.process_env, self.env, os.environ):
            if not isinstance(env, dict) and not hasattr(env, 'items'):
                continue
            for value in secret_values(env):
                core = value.strip('\r\n')
                if len(core.strip()) < 4:
                    continue
                forms.add(core)
                stripped = core.strip()
                if len(stripped) >= 4:
                    forms.add(stripped)
        forms.discard('')
        return sorted(forms, key=len, reverse=True)

    def _redact_verify_text(self, step, text, mask_trailing=False):
        if text is None:
            return ''
        text = self.scrub(text, mask_trailing=mask_trailing)
        secrets = self._verify_secrets(step)
        if secrets:
            text = redact(text, secrets, mask_trailing=mask_trailing)
        return text

    def _worktree_fingerprint(self, root):
        snap = orch.snapshot(cwd=root)
        raw = json.dumps(snap, ensure_ascii=False, sort_keys=True,
                         separators=(',', ':')).encode('utf-8')
        return hashlib.sha256(raw).hexdigest()

    def _verify_step(self, step, row):
        sid = step["step_id"]
        if row.get("verify_rc") is not None:
            self._after_verify(step, row, row.get('agent_id') or row.get('worker_id'))
            return row.get("verify_rc")
        if row.get("verify_started"):
            msg = f"{sid} verify_cmd interrupted; refusing to rerun"
            self._step_errors[sid] = msg
            row.update(status='FAILED', error=self.scrub(msg, reason=True)[:300])
            self.save()
            return None
        row["verify_started"] = True
        row["status"] = "VERIFYING"
        self.save()
        wt_info = self._worktree_for(sid)
        if wt_info is None:
            wt_info = {'step_id': sid, 'path': row.get('worktree_path', ''),
                       'branch': row.get('branch', ''), 'base_sha': self.base_sha}
        wt_mod = orch._require_worktrees()
        try:
            env = wt_mod.build_worktree_env(wt_info, step.get('env'))
        except wt_mod.WorktreeError as exc:
            return self._finish_verify(step, row, 127, str(exc), wt_info.get('path', ''))
        if self.process_env is not None:
            env = merge_env(self.process_env, env)
        cwd = row.get("worktree_path") or wt_info.get("path", "")
        rc, output = orch.run_verify(step["verify_cmd"], cwd, step['timeout'], env=env)
        return self._finish_verify(step, row, rc, output, cwd)

    def _finish_verify(self, step, row, rc, output, cwd=''):
        sid = step["step_id"]
        output = self._redact_verify_text(step, output)
        row["verify_rc"] = rc
        row["verify_output"] = output
        failed = rc != 0
        if failed:
            msg = f"{sid} verify_cmd failed (rc {rc}): {output[:200]}"
            self._step_errors[sid] = msg
            row.update(status='FAILED',
                       error=self._redact_verify_text(step, msg, mask_trailing=True))
        else:
            try:
                row["verify_sha256"] = self._worktree_fingerprint(
                    cwd or row.get('worktree_path', ''))
            except (GitError, OSError) as exc:
                failed = True
                msg = f"{sid} cannot fingerprint verified worktree: {exc}"
                self._step_errors[sid] = msg
                row.update(status='FAILED',
                           error=self._redact_verify_text(step, msg, mask_trailing=True))
        self.save()
        self._after_verify(step, row, row.get('agent_id') or row.get('worker_id'),
                           verify_failed=failed)
        return rc

    def _after_verify(self, step, row, agent_id, verify_failed=None):
        sid = step["step_id"]
        verify_cmd = step.get("verify_cmd")
        if verify_failed is None:
            verify_failed = row.get("verify_rc") != 0
            if verify_failed:
                msg = (row.get("error")
                       or f"{sid} verify_cmd failed (rc {row['verify_rc']})")
                self._step_errors[sid] = msg
                row.update(status='FAILED', error=self.scrub(msg))
        failed = verify_failed
        if verify_cmd is not None:
            try:
                changed, rc, error = orch.check_files(
                    {'git': True, 'head': self.base_sha}, step['allow'],
                    step['no_commit'], False, cwd=row['worktree_path'])
            except GitError as exc:
                msg = str(exc)
                self._step_errors[sid] = msg
                row.update(status='FAILED',
                           error=self.scrub(msg, reason=True)[:300])
                self.save()
                return
            self._step_changes[sid] = list(changed)
            error = str(error or '')
            if rc:
                failed = True
                if error:
                    self._step_errors[sid] = error
                row.update(status='FAILED', error=self.scrub(error))
            if not failed and row.get("verify_rc") == 0:
                stored = row.get("verify_sha256")
                if stored:
                    try:
                        current = self._worktree_fingerprint(row['worktree_path'])
                    except (GitError, OSError) as exc:
                        current = None
                        msg = f"{sid} cannot fingerprint worktree: {exc}"
                    else:
                        msg = f"{sid} worktree content changed after verification"
                    if current != stored:
                        failed = True
                        self._step_errors[sid] = msg
                        row.update(status='FAILED', error=self.scrub(msg))
        if not failed:
            row.update(status='DONE', error='')
            row["archived"], _ = orch.archive_quietly(agent_id, **self._rt_kwargs())
        self.save()

    def _observe_step(self, step, row):
        sid = step["step_id"]
        try:
            store = orch.recover(self.run_id, row, **self._rt_kwargs())
            state = orch.current(store, row)
        except (OSError, ValueError, KeyError) as exc:
            msg = str(exc)
            self._step_errors[sid] = msg
            row.update(status="FAILED", error=self.scrub(msg, reason=True)[:300])
            self.save()
            return
        status = state["status"]
        if status in orch.INPUT:
            row.update(status="NEEDS_INPUT", error=orch.permission_summary(store, state, self.scrub))
            self.save()
        elif status == rt.COMPLETED:
            agent_id = row.get("agent_id") or row.get("worker_id")
            text = orch.extract_reply(agent_id, 60, **self._rt_kwargs())
            row["reply_summary"] = "\n".join(self.scrub(text, reason=True).splitlines()[:8])[:800]
            ok, reason = orch.matches_expected(
                text, sid, "impl", self.scrub,
                allow_skipped=step.get("verify_cmd") is not None)
            if ok:
                token = next(
                    (m[1] for line in orch.clean_lines(text) if (m := orch.STATUS_LINE_RE.match(line))), ""
                ).lower().rstrip(".").strip()
                if token in ("완료", "done"):
                    try:
                        changed, rc, error = orch.check_files(
                            {'git': True, 'head': self.base_sha}, step['allow'],
                            step['no_commit'], False, cwd=row['worktree_path'])
                    except GitError as exc:
                        msg = str(exc)
                        self._step_errors[sid] = msg
                        row.update(status='FAILED', error=self.scrub(msg, reason=True)[:300])
                        self.save()
                        return
                    self._step_changes[sid] = list(changed)
                    error = str(error or '')
                    if rc:
                        if error:
                            self._step_errors[sid] = error
                        row.update(status='FAILED', error=self.scrub(error))
                    else:
                        verify_cmd = step.get("verify_cmd")
                        if verify_cmd is None:
                            row.update(status='DONE', error='')
                            row["archived"], _ = orch.archive_quietly(
                                agent_id, **self._rt_kwargs())
                        elif row.get("verify_rc") is not None:
                            self._after_verify(step, row, agent_id)
                            return
                        elif row.get("verify_started"):
                            msg = f"{sid} verify_cmd interrupted; refusing to rerun"
                            self._step_errors[sid] = msg
                            row.update(status='FAILED',
                                       error=self.scrub(msg, reason=True)[:300])
                        else:
                            row.update(status="VERIFY_PENDING", error="")
                else:
                    token = token or "blocked"
                    self._step_errors[sid] = token
                    row.update(status="FAILED", error=self.scrub(token, reason=True))
            else:
                self._step_errors[sid] = reason
                row.update(status="FAILED", error=self.scrub(reason, reason=True)[:300])
            self.save()
        elif status in rt.TERMINAL_STATES:
            detail = state.get('error')
            message = f"{status}: {detail}" if detail else status
            self._step_errors[sid] = message
            row.update(status="FAILED",
                       error=self.scrub(message, mask_trailing=True)[:300])
            self.save()
        elif row['status'] == 'NEEDS_INPUT':
            row.update(status='RUNNING', error='', started_at_epoch=time.time())
            self.save()

    def _stopped(self, row):
        if not row.get('worker_id'):
            return True
        try:
            store = orch.recover(self.run_id, row, **self._rt_kwargs())
            deadline = time.monotonic() + 3
            while is_locked(store.lock_path) and time.monotonic() < deadline:
                time.sleep(.05)
            status = orch.current(store, row)['status']
            # RETRY_WITH_APPROVAL is published after the child exits, before unlock.
            return status in rt.TERMINAL_STATES and not is_locked(store.lock_path)
        except (OSError, ValueError, KeyError):
            return False

    def _fail_step(self, sid, message):
        msg = str(message)
        self._step_errors[sid] = msg
        self.state['steps'][sid].update(
            status='FAILED', error=self.scrub(msg, reason=True)[:300])
        self.save()

    def _check_worktree_git(self, item):
        root = item.get('path')
        if not root or not Path(root).is_dir():
            raise GitError(f"worktree missing: {root}")
        orch.git_root(cwd=root)
        if not orch.git_head(cwd=root):
            raise GitError(f"cannot resolve git HEAD: {root}")
        orch.staged_entries(cwd=root)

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
        rt.permission_notice(
            ((s['provider'], str(self.cwd), s.get('mode')) for s in pending
             if not s.get('read_only')),
            orch.profile_home_for(self.home, self.env))
        for step in self.steps:
            step.setdefault('timeout', timeout or self.default_timeout or 540)
        warnings = []
        config_home = orch.profile_home_for(self.home, self.env)
        _, budget = orch.load_budget(config_home)
        if pending and budget:
            root = rt.runtime_root(home=self.home, env=self.env)
            providers = dict.fromkeys(orch.resolve_profile(s['provider'], home=config_home,
                                                           project_dir=self.cwd)['provider']
                                      for s in pending)
            for provider in providers:
                reason, incomplete = orch.usage.check_budget(root, provider, budget.get(provider, {}))
                for message in incomplete + ([reason] if reason else []):
                    warning = f'WARNING: {message}; parallel budget is not a hard cap.'
                    warnings.append(warning)
                    orch._emit(out if out is not None else emit, self.scrub(warning))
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
                if (row['status'] in ('launching', 'RUNNING') and
                        time.time() >= row['started_at_epoch'] + step['timeout']):
                    timed_out = True
                    orch.cancel_worker(orch.recover(self.run_id, row, **self._rt_kwargs()))
                    if not self._stopped(row):
                        self.failure_detail = 'Timeout; worker stop not confirmed'
                        row['error'] = 'Timeout; worker stop not confirmed'
                        self.save()
                        return 124
                    self._step_errors[sid] = 'Timeout'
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
            for step in self.steps:
                row = rows[step['step_id']]
                if (row['status'] == 'DONE' and step.get('verify_cmd') is not None
                        and row.get('verify_rc') is None):
                    # Older states could mark a step DONE without running verify_cmd.
                    row['status'] = 'VERIFY_PENDING'
                    self.save()
                elif (row['status'] == 'DONE' and step.get('verify_cmd') is not None
                        and not row.get('verify_sha256')):
                    msg = f"{step['step_id']} verify_cmd result has no fingerprint"
                    self._step_errors[step['step_id']] = msg
                    row.update(status='FAILED',
                               error=self.scrub(msg, reason=True)[:300])
                    self.save()
            for step in self.steps:
                row = rows[step['step_id']]
                if row['status'] not in ('VERIFY_PENDING', 'VERIFYING'):
                    continue
                rc = self._verify_step(step, row)
                if rc == 124:
                    timed_out = True

        if not active and all(self._stopped(row) for row in rows.values()):
            try:
                excluded = set(self.state.get('cleaned_steps', [])) | set(merged)
                remaining = [item for item in self.state['worktrees']
                             if item['step_id'] not in excluded]
                valid = []
                for item in remaining:
                    try:
                        self._check_worktree_git(item)
                    except (GitError, OSError) as exc:
                        self._fail_step(item['step_id'], exc)
                        continue
                    valid.append(item)
                prediction = wt.predict_conflicts(self.repo_root, self.base_sha, valid)
                failed_snapshots = prediction.pop('failed', None) or {}
                for sid, message in failed_snapshots.items():
                    if sid in rows:
                        self._fail_step(sid, message)
                if failed_snapshots:
                    valid = [item for item in valid
                             if item['step_id'] not in failed_snapshots]
                # A completed worktree may have changed while another step awaited input.
                removed = False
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
                        stored = rows[sid].get('verify_sha256')
                        if stored and self._worktree_fingerprint(root) != stored:
                            msg = f"{sid} worktree content changed after verification"
                            self._step_errors[sid] = msg
                            rows[sid].update(status='FAILED', error=msg)
                            valid = [item for item in valid
                                     if item['step_id'] != sid]
                            removed = True
                            continue
                        allowed = {os.path.relpath(os.path.join(root, p), root)
                                   for p in by_id[sid]['allow']}
                        paths = (set(snapshot_info['changed_files'])
                                 | orch.staged_entries(cwd=root).keys())
                    except (GitError, OSError) as exc:
                        self._fail_step(sid, exc)
                        valid = [item for item in valid if item['step_id'] != sid]
                        removed = True
                        continue
                    outside = sorted(p for p in paths if os.path.normpath(p) not in allowed)
                    if outside:
                        rows[sid].update(status='FAILED', error='UNEXPECTED: ' + ', '.join(outside))
                if removed:
                    prediction = wt.predict_conflicts(self.repo_root, self.base_sha, valid)
                if merged:
                    prediction['worktrees'].update({sid: saved[sid] for sid in merged})
                    del self.state['merged_snapshots']
                self.state['prediction'] = prediction
            except GitError as exc:
                self.failure_detail = str(exc)
                self.save()
                raise
            except Exception as exc:
                msg = str(exc)
                self.failure_detail = msg or type(exc).__name__
                self.state['prediction'] = {'error': self.scrub(msg, reason=True)[:300] or type(exc).__name__}
        elif not active:
            self.state['prediction'] = {'error': 'Worker stop not confirmed'}

        self.save()

        lines = [
            f"PARALLEL RUN: {self.run_id} | base_sha: {self.base_sha[:12]} | "
            f"max_parallel: {self.max_parallel}"
        ]
        keep = []
        for step in self.steps:
            sid = step["step_id"]
            row = self.state["steps"][sid]
            parts = [sid, row["status"]]
            if row.get("branch"):
                parts.append(row["branch"])
            if row.get("error"):
                reason = row["error"]
                if sid not in self._step_errors:
                    reason = self.reason_scrub(sid, row, reason)
                setup = SETUP_OUTPUT.search(self._step_errors.get(sid) or "")
                if out is sys.stdout and setup:  # output stays in a log
                    reason = f"Setup failed (rc {setup[1]})"
                    log = orch.setup_log_path(self.state_path, sid)
                    try:
                        orch.write_private(log, self.scrub(setup[2]).encode("utf-8", "backslashreplace"))
                        reason += f"; log: {log}"
                    except OSError:
                        pass
                if (out is sys.stdout and row.get("verify_rc") not in (None, 0)
                        and "verify_cmd failed" in reason):  # output stays in a log
                    reason = orch.verify_failure(self.state_path, sid, row["verify_rc"],
                                                 row.get("verify_output", ""))
                parts.append(self.scrub(reason, mask_trailing=True, reason=True))
            lines.append(" ".join(parts))
            if row["status"] in ("NEEDS_INPUT", "FAILED"):
                keep.append(lines[-1].split("\n", 1)[0])
            if row['status'] == 'FAILED' and row.get('worktree_path'):
                lines.append(f"Inspect failed worktree: {row['worktree_path']}. "
                             f"Preview cleanup: clean --state {self.state_path} --step {sid}. "
                             "Add --approve to remove it; --force discards unmerged changes.")

        pred = self.state.get("prediction")
        if isinstance(pred, dict):
            if pred.get("error"):
                lines.append(f"PREDICTION: error "
                             f"({self.scrub(pred['error'], mask_trailing=True)})")
            elif pred.get("conflicts"):
                lines.append(f"PREDICTION: {len(pred['conflicts'])} conflict(s)")
            else:
                lines.append("PREDICTION: clean")

        if any(self.state["steps"][s["step_id"]]["status"] == "NEEDS_INPUT" for s in self.steps):
            lines.append(orch.APPROVAL_NEXT)
        else:
            lines.append(f"NEXT: merge|clean --state {self.state_path} (preview; "
                         "add --approve only with user approval)")
        keep.append(lines[-1])
        output = "\n".join(lines)
        self.last_output = '\n'.join(warnings + [output])
        if timed_out and not self.failure_detail:
            self.failure_detail = 'Timeout'
        text = orch.cap_output(
            self.scrub(output), orch.OUTPUT_LIMIT,
            self.state_path.with_name(self.state_path.name + ".log"),
            [self.scrub(line) for line in keep],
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
    return orch.file_lock('run-parallel-' + hashlib.sha256(str(Path(path).resolve()).encode()).hexdigest())


def cmd_run_parallel(args):
    from . import api
    try:
        if args.dry_run:
            api.run_parallel(args.plan, args.state, args.run_id, args.max_parallel,
                             args.timeout, dry_run=True, out=sys.stdout,
                             redact_output=False, _validate_run_id=False)
            return
        api.run_parallel(args.plan, args.state, args.run_id, args.max_parallel,
                         args.timeout, out=sys.stdout, redact_output=False,
                         _validate_run_id=False)
    except api.LiteOrcheError as exc:
        if exc.code in ('run_error', 'timeout', 'waiting_for_approval', 'approval_submitted',
                        'approval_unavailable') and exc.result is not None:
            sys.exit(exc.exit_code)
        if exc.code == 'git_error':
            sys.stderr.write(f"{exc.message}\n")
        else:
            sys.stderr.write(f"run-parallel: {exc.message}\n")
        sys.exit(exc.exit_code)
    sys.exit(0)


def format_merge(result, args):
    plan = result.get('plan') or []
    head = ['MERGE ' + ('applied' if result.get('applied') else
                        'done (no changes)' if result.get('approved') else 'preview'),
            'conflicts: ' + ('yes' if result.get('has_conflicts') else 'none')]
    if result.get('drift'):
        head.append('drift: ' + ', '.join(result['drift']))
    if result.get('commit_sha'):
        head.append('commit: ' + result['commit_sha'])
    lines = [' | '.join(head)]
    lines.extend('%s: %s' % (item['step_id'], ', '.join(item.get('changed_files') or []) or 'no changes')
                 for item in plan)
    lines.extend('CONFLICT %s' % ', '.join(item.get('files') or []) if item.get('files')
                 else 'CONFLICT %s' % item for item in result.get('conflicts') or [])
    if result.get('error'):
        lines.append('ERROR: %s' % result['error'])
    elif not result.get('approved'):
        lines.append('NEXT: with user approval, add --approve [--commit]')
    return '\n'.join(lines)


def format_clean(result, args):
    done = result.get('cleaned_steps') or []
    if result.get('approved'):
        lines = ['CLEANED: ' + (', '.join(done) or 'none')]
    else:
        lines = ['CLEAN preview']
        lines.extend('%s: %s (%s)' % (item['step_id'], item.get('path'), item.get('branch'))
                     for item in result.get('targets') or [])
    if result.get('error'):
        lines.append('ERROR: %s' % result['error'])
    elif not result.get('approved'):
        lines.append('NEXT: with user approval, add --approve (--force discards unmerged changes)')
    return '\n'.join(lines)


def cmd_merge(args):
    from . import api
    try:
        result = api.merge(args.state, approve=args.approve, commit=args.commit,
                           step_ids=args.step, legacy=True)
        sys.stdout.write(orch.cap_output(format_merge(result, args)) + "\n")
        if isinstance(result, dict) and result.get("ok") is False:
            sys.exit(1)
    except api.LiteOrcheError as exc:
        if exc.code == 'git_error':
            sys.stderr.write(f"{exc.message}\n")
        else:
            sys.stderr.write(f"merge: {exc.message}\n")
        sys.exit(exc.exit_code)


def cmd_clean(args):
    from . import api
    try:
        result = api.clean(args.state, approve=args.approve, force=args.force,
                           step_ids=args.step, legacy=True)
        sys.stdout.write(orch.cap_output(format_clean(result, args)) + "\n")
        if isinstance(result, dict) and result.get("ok") is False:
            sys.exit(1)
    except api.LiteOrcheError as exc:
        if exc.code == 'git_error':
            sys.stderr.write(f"{exc.message}\n")
        else:
            sys.stderr.write(f"clean: {exc.message}\n")
        sys.exit(exc.exit_code)


# Import after definitions because orchestration re-exports this module's commands.
from . import orchestration as orch

