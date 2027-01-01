"""Parallel worktree runs and their merge and cleanup commands."""

from concurrent.futures import ThreadPoolExecutor, wait
from copy import deepcopy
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
import threading
import time

from . import runtime as rt
from . import steer
from .git_checks import GitError
from .platform_compat import (_windows_job, atomic_write_json, clean_env, env_value, is_locked,
                              merge_env, redact, resolve_safe_executable, run_process_group,
                              secret_values, terminate_process_tree)
from .profiles import ProfileError


SETUP_OUTPUT = re.compile(r"Setup failed \((-?\d+)\): (.*)", re.DOTALL)


def _verify_command(value, name):
    if isinstance(value, str):
        if not value.strip():
            raise orch.RunError(f'{name} must not be empty', code=2)
    elif value is not None and not (isinstance(value, list) and value and all(
            isinstance(arg, str) and arg for arg in value)):
        raise orch.RunError(f'{name} must be a string or list', code=2)
    return value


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
        self.max_usage = orch._max_usage(plan)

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

        merge_verify = _verify_command(plan.get('merge_verify_cmd'), 'merge_verify_cmd')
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
            if step.get('review') and (not isinstance(step.get('review_provider'), str)
                                       or not step['review_provider'].strip()):
                raise orch.RunError(f'step {sid}: review_provider required when review is true', code=2)
            if step.get('review') and not isinstance(step.get('require_change', True), bool):
                raise orch.RunError(f'step {sid}: require_change must be boolean', code=2)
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
            step['verify_cmd'] = _verify_command(step.get('verify_cmd'), f'step {sid}: verify_cmd')
            if 'child' in step:
                child.validate_step(step, orch.profile_home_for(home, self.env), self.cwd)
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
        if merge_verify is not None:
            self.state['merge_verify_cmd'] = merge_verify
            self.state.setdefault('merge_verify_timeout', timeout or 540)
        self.reviewed = any(step.get('review') for step in self.steps)
        self._state_lock = threading.RLock()
        self._verify_lock = threading.Lock()
        self.steer_notes = []
        self._interrupted = threading.Event()
        if 'fix_cycles' in plan:
            orch.validate_setting('fix_cycles', plan['fix_cycles'])
        if self.reviewed:
            if 'fix_cycles' not in self.state:
                self.state['fix_cycles'] = (plan['fix_cycles'] if 'fix_cycles' in plan else
                                            orch.load_setting('fix_cycles', orch.profile_home_for(home, self.env)))
            orch.validate_setting('fix_cycles', self.state['fix_cycles'])
            for key in ('snapshots', 'review_snapshots', 'fix_snapshots'):
                self.state.setdefault(key, {})
            for step in self.steps:
                sid = step['step_id']
                row = self.state['steps'][sid]
                step['review'] = bool(step.get('review'))
                step.setdefault('require_change', bool(step['allow']) and step['review'])
                if 'review_required' not in row:
                    # Earlier parallel runs ignored review, even when the plan requested it.
                    if row['status'] != 'pending':
                        row.setdefault('attempts', None)
                    if row['status'] == 'DONE' and step['review'] and sid not in self.state['merged_steps']:
                        row['status'] = 'RUNNING'
                    if row.get('verify_rc') == 0:
                        row['verify_done_phase'] = 'impl'
                        row['verify_started'] = False
                row['review_required'] = step['review']
                if step.get('child'):
                    row.setdefault('phase', 'child')
                    row.setdefault('round', 0)
                    row['max_rounds'] = step['max_rounds']
                for key, value in orch.Run._new_row().items():
                    row.setdefault(key, value)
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

    def _run_command(self, cmd, *, cwd, env, timeout, combine_output=False):
        # Pool threads don't receive Ctrl-C. Poll the same process group (and Windows
        # job) throughout communicate, including when a descendant holds the pipes.
        if self._interrupted.is_set():
            raise KeyboardInterrupt
        if isinstance(cmd, list):
            cmd = [resolve_safe_executable(cmd[0], cwd=cwd, env=env), *cmd[1:]]
        options = (dict(creationflags=subprocess.CREATE_NEW_PROCESS_GROUP) if os.name == 'nt'
                   else dict(start_new_session=True))
        job = _windows_job() if os.name == 'nt' else None
        if job is not None:
            options['creationflags'] |= job.CREATE_SUSPENDED
        try:
            with subprocess.Popen(cmd, cwd=cwd, env=env, shell=isinstance(cmd, str),
                                  stdout=subprocess.PIPE, encoding='utf-8', errors='replace',
                                  stderr=subprocess.STDOUT if combine_output else subprocess.PIPE,
                                  **options) as proc:
                try:
                    if job is not None:
                        job.start(proc)
                    deadline = time.monotonic() + timeout
                    while not self._interrupted.is_set():
                        remaining = deadline - time.monotonic()
                        if remaining <= 0:
                            raise subprocess.TimeoutExpired(cmd, timeout)
                        try:
                            stdout, stderr = proc.communicate(timeout=min(.1, remaining))
                        except subprocess.TimeoutExpired:
                            continue
                        return subprocess.CompletedProcess(cmd, proc.returncode, stdout, stderr)
                    raise KeyboardInterrupt
                except BaseException:
                    try:
                        if job is None or not job.terminate():
                            terminate_process_tree(proc.pid)
                    except (OSError, ValueError, subprocess.SubprocessError):
                        pass
                    finally:
                        if proc.poll() is None:
                            try:
                                proc.kill()
                            except PermissionError:
                                if os.name != 'nt':
                                    raise
                        if os.name == 'nt':
                            # Do not wait on reader threads if a descendant kept a pipe open.
                            proc.stdout = proc.stderr = None
                    raise
        finally:
            if job is not None:
                job.close()

    def _run_setup(self, wt, wt_info, setup_cmd, env, timeout):
        if self.process_env is None and not self.reviewed:
            return wt.run_setup(wt_info, setup_cmd, env=env, timeout=timeout)
        injected = wt.build_worktree_env(wt_info)
        extra = {key: value for key, value in (env or {}).items() if key not in injected}
        variables = clean_env(overrides=self._child_env(wt.build_worktree_env(wt_info, extra)))
        runner = self._run_command if self.reviewed else run_process_group
        try:
            result = runner(setup_cmd, cwd=wt_info['path'], env=variables,
                            timeout=timeout, combine_output=True)
        except subprocess.TimeoutExpired as exc:
            error = TimeoutError if self.reviewed else wt.WorktreeError
            raise error(f'Setup timed out after {timeout}s') from exc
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
            "STEP | PROFILE | BRANCH | SETUP | VERIFY" + (" | REVIEW" if self.reviewed else ""),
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
            ] + ([step['review_provider'] if step['review'] else 'no'] if self.reviewed else [])))
        if self.state.get('merge_verify_cmd') is not None:
            lines.append(f"merge_verify_cmd: {self.state['merge_verify_cmd']}")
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

    def _ensure_worktree(self, wt, sid, row, save):
        wt_info = self._worktree_for(sid)
        if wt_info is None:
            core_home = (rt.ScopedHome(self.home, self.env)
                         if self.process_env is not None and self.env is not None
                         else self.home)
            wt_info = wt.create_worktree(
                self.repo_root, self.run_id, sid, self.base_sha,
                worktree_root=self.worktree_root, branch_prefix=self.branch_prefix, home=core_home)
            self.state['worktrees'].append(wt_info)
            row['worktree_path'] = str(wt_info.get('path', ''))
            row['branch'] = str(wt_info.get('branch', ''))
            save()
        return wt_info

    def _setup_step(self, wt, wt_info, step, row, save):
        env = wt.build_worktree_env(wt_info, step.get('env'))
        if step.get('setup_cmd') is not None and not row.get('setup_done'):
            result = self._run_setup(wt, wt_info, step['setup_cmd'], env, step['timeout'])
            if isinstance(result, dict) and (
                    result.get('ok') is False or result.get('returncode', 0) != 0):
                raise wt.WorktreeError(result.get('error') or result.get('stderr') or 'setup_cmd failed')
            row['setup_done'] = True
            save()
        return env

    def _start_step(self, wt, step, row):
        sid = step['step_id']
        try:
            wt_info = self._ensure_worktree(wt, sid, row, self.save)
            env = self._setup_step(wt, wt_info, step, row, self.save)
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
            from . import bug_report
            bug_report.remember_step_failure(self, exc)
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
        rc, output = orch.verify_worker(self, row, step, cwd, env)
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
            from . import bug_report
            bug_report.remember_step_failure(self, exc)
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

    def _apply_pending_steer(self, step, row):
        """Deliver a steer request to a non-reviewed implementation worker."""
        worker = row.get('impl_worker_id')
        if (not worker or row.get('status') not in ('launching', 'RUNNING', 'NEEDS_INPUT')
                or row.get('phase', 'impl') != 'impl'):
            return False
        try:
            store = orch.recover(self.run_id, row, **self._rt_kwargs())
            state = orch.current(store, row)
        except (OSError, ValueError, KeyError):
            return False
        attempt = state.get('attempt_id')
        record = steer.read(store, attempt) if attempt else None
        if not record or record.get('status') not in steer.OPEN:
            return False
        host = _WorktreeStep(self, step)
        host.cwd = Path(row.get('worktree_path') or '')
        host.row.setdefault('changed', [])
        host._steer_interrupt = None
        try:
            if record.get('mode') == 'followup':
                if state.get('status') != rt.COMPLETED:
                    return False
                host._deliver_followup(step, host.row, store, record)
            elif record.get('replace'):
                host._apply_replace(step, host.row, store, record,
                                    time.monotonic() + step['timeout'])
            else:
                host._apply_steer(step, host.row, store, record,
                                  time.monotonic() + step['timeout'])
        finally:
            self.steer_notes.extend(host.steer_notes)
        return True

    def execute(self, timeout=None, *, out=None, emit=None):
        self._step_cause = None
        wt = orch._require_worktrees()
        rows = self.state['steps']
        previous = (self.state.get('prediction') or {}).get('worktrees', {})
        merged = self.state.get('merged_steps', [])
        if merged:
            saved = self.state.setdefault('merged_snapshots', {})
            saved.update({sid: previous[sid] for sid in merged if sid in previous})
        self.state['prediction'] = None
        if self.state.get('stop_reason') == 'limit':
            self.state.pop('stop_reason')
            self.state.pop('limit_reason', None)
        pending = [s for s in self.steps if rows[s['step_id']]['status'] == 'pending']
        by_id = {s['step_id']: s for s in self.steps}
        rt.permission_notice(
            ((s['worker_provider'] if s.get('child') else s['provider'], str(self.cwd), s.get('mode'))
             for s in pending if not s.get('read_only')),
            orch.profile_home_for(self.home, self.env))
        for step in self.steps:
            step.setdefault('timeout', timeout or self.default_timeout or 540)
        warnings = orch.start_warnings(self)
        for warning in warnings:
            orch._emit(out if out is not None else emit, self.scrub(warning))
        check_usage = orch._usage_checker(self)
        limit_reason = ''

        usage_lock = threading.Lock()

        def check_launch(step):
            nonlocal limit_reason
            with usage_lock:
                reason, messages = check_usage(step)
                for message in messages:
                    warning = f'WARNING: {message}; parallel budget is not a hard cap.'
                    warnings.append(warning)
                    orch._emit(out if out is not None else emit, self.scrub(warning))
                if reason:
                    limit_reason = self.scrub(reason, reason=True)[:300]
                return not reason

        self._check_launch = check_launch

        def next_pending():
            if any(r.get('steer_pending') for r in rows.values()):
                pending.clear()  # Hold later steps until the instruction is delivered.
                return None
            step = pending.pop(0)
            if limit_reason or not check_launch(step):
                pending.clear()  # Stop scheduling, not the workers already in flight.
                return None
            return step

        live = ('launching', 'RUNNING', 'NEEDS_INPUT')
        timed_out = False
        active = [sid for sid, row in rows.items() if row['status'] in live]
        if self.reviewed:
            # Resume existing workers first. Each task owns a slot through its last review.
            resume = [s for s in self.steps
                      if rows[s['step_id']]['status'] not in ('pending', 'DONE', 'FAILED')]
            self.save()
            self._interrupted = threading.Event()
            with ThreadPoolExecutor(max_workers=self.max_parallel) as pool:
                try:
                    waiting = {pool.submit(_WorktreeStep(self, step).execute, wt) for step in resume}
                    while pending or waiting:
                        # Never queue unchecked implementations behind occupied slots.
                        while pending and len(waiting) < self.max_parallel:
                            step = next_pending()
                            if step is None:
                                break
                            waiting.add(pool.submit(_WorktreeStep(self, step).execute, wt))
                        # An unbounded wait can defer Ctrl-C on Windows.
                        done, waiting = wait(waiting, timeout=.1)
                        for future in done:
                            if future.result() == 124:
                                timed_out = True
                except KeyboardInterrupt:
                    self._interrupted.set()
                    raise
            active = []
        while pending or active:
            while pending and len(active) < self.max_parallel:
                step = next_pending()
                if step is None:
                    break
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
                try:
                    if self._apply_pending_steer(step, row):
                        row = rows[sid]
                except orch.RunError as exc:
                    timed_out = timed_out or exc.code == 124
                    message = str(exc) or type(exc).__name__
                    self._step_errors[sid] = message
                    if getattr(exc, 'status', None) == 'NEEDS_INPUT':
                        row['status'] = 'NEEDS_INPUT'
                    else:
                        row['status'] = 'FAILED'
                    row['error'] = self._redact_verify_text(step, message,
                                                            mask_trailing=True)[:300]
                    self.save()
                    if row['status'] not in live:
                        active.remove(sid)
                    continue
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

        if not self.reviewed and not active and all(self._stopped(row) for row in rows.values()):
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

        excluded = set(self.state.get('cleaned_steps', [])) | set(merged)
        if limit_reason:
            # Interrupted setup can leave a worktree even for a pending step.
            excluded.update(sid for sid, row in rows.items() if row['status'] == 'pending')
        if self.reviewed:
            for sid, row in rows.items():
                if sid in excluded:
                    continue
                if row['status'] == 'DONE':
                    if row.get('review_required') and row.get('review_status') != 'pass':
                        self._fail_step(sid, f'{sid} review not passed')
                    elif ((by_id[sid].get('verify_cmd') and row.get('verify_rc') != 0)
                          or ((by_id[sid].get('verify_cmd') or row.get('review_required'))
                              and not row.get('verify_sha256'))):
                        self._fail_step(sid, f'{sid} missing verified content')
                    elif not self._stopped(row):
                        self._fail_step(sid, 'Worker stop not confirmed')
                if row['status'] != 'DONE':
                    excluded.add(sid)
        if self.reviewed or (not active and all(self._stopped(row) for row in rows.values())):
            try:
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

        if limit_reason:
            self.state.update(stop_reason='limit', limit_reason=limit_reason)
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
            if step.get('review'):
                parts.append(f"({orch.phase_label(row)}; review: {row['review_status'] or 'pending'})")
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

        for note in self.steer_notes:
            lines.append(self.scrub(note))
            keep.append(lines[-1])
        if limit_reason:
            lines.append(f'STATUS: limit | {limit_reason}; parallel budget is not a hard cap.')
            keep.append(lines[-1])
        if any(row['status'] == 'NEEDS_INPUT' for row in rows.values()):
            next_line = orch.APPROVAL_NEXT
            if limit_reason:
                next_line = next_line.removesuffix('.') + ' when the limit clears.'
            lines.append(next_line)
        elif limit_reason:
            lines.append('NEXT: Rerun the same command and state when the limit clears.')
        else:
            lines.append(f"NEXT: merge|clean --state {self.state_path} (preview; "
                         "add --approve only with user approval)")
            if (not timed_out and pred and 'error' not in pred
                    and all(row['status'] == 'DONE' for row in rows.values())):
                keep.append(lines[-1])
                lines.append(orch.HANDOFF_NEXT)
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
        if limit_reason and all(row['status'] in ('DONE', 'pending', 'limit') for row in rows.values()):
            return 0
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
    if result.get('merge_verify_cmd') is not None:
        lines.append(f"merge_verify_cmd: {result['merge_verify_cmd']}")
        if result.get('merge_verified'):
            lines.append('Merge verification passed.')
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
                           step_ids=args.step, legacy=True, _require_preview=True)
        if result.get('merge_verify_output'):
            path = Path(args.state).resolve()
            log = path.with_name(path.name + '.merge-verify.log')
            try:
                orch.write_private(log, (result['merge_verify_output'] + '\n').encode('utf-8', 'backslashreplace'))
                result['error'] += f'; log: {log}'
            except OSError:
                pass
        keep = ['ERROR: %s' % result['error']] if result.get('error') else []
        sys.stdout.write(orch.cap_output(format_merge(result, args), keep=keep) + "\n")
        if isinstance(result, dict) and result.get("ok") is False:
            sys.exit(124 if result.get('merge_verify_rc') == 124 else 1)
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
                           step_ids=args.step, legacy=True, _require_preview=True)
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
from . import orchestration as orch, child


class _WorktreeStep(orch.Run):
    """Run one sequential step against private state, publishing complete checkpoints."""

    def __init__(self, parent, step):
        self.parent = parent
        self._check_launch = getattr(parent, '_check_launch', None)
        self.step = dict(step)
        self.sid = sid = step['step_id']
        self.run_id = parent.run_id
        self.state_path = parent.state_path
        self.home, self.env, self.process_env = parent.home, parent.env, parent.process_env
        self.scrub = parent.scrub
        self._saved_state_hash = None
        self._retry_fix_sha256 = None
        self.verify_outputs = {}
        self.steer_notes = []
        self.row = deepcopy(parent.state['steps'][sid])
        self.state = {'fix_cycles': parent.state.get('fix_cycles')}
        for key in ('snapshots', 'fix_snapshots', 'review_snapshots'):
            saved = parent.state.get(key) or {}
            self.state[key] = {sid: deepcopy(saved[sid])} if sid in saved else {}
        # Include setup changes and work done by an older parallel implementation.
        self.state['snapshots'].setdefault(sid, {'git': True, 'head': parent.base_sha})
        self._steer_interrupt = getattr(parent, '_interrupted', None)

    def save(self):
        parent, sid = self.parent, self.sid
        # A quota pause happens before dispatch, so the cancelled fix still owns its edits.
        if self._retry_fix_sha256 and self.row.get('paused_phase') == 'fix':
            self.row['retry_worker'] = self._retry_fix_sha256
        work = self.row.get('child_work')
        if work and work.get('worker_id'):
            # Keep the normal approval and status paths pointed at the active attempt.
            for key in ('worker_id', 'attempt_id', 'impl_worker_id', 'impl_attempt_id', 'read_only'):
                self.row[key] = work.get(key)
            if self.row['status'] != 'FAILED':
                self.row['status'] = 'RUNNING' if work['status'] == 'DONE' else work['status']
        with parent._state_lock:
            parent.state['steps'][sid] = deepcopy(self.row)
            for key in ('snapshots', 'fix_snapshots', 'review_snapshots'):
                if key in parent.state and sid in self.state[key]:
                    parent.state[key][sid] = deepcopy(self.state[key][sid])
            parent._step_changes[sid] = list(self.row.get('changed') or [])
            parent.save()

    def _check_content(self, expected):
        if not expected or self.parent._worktree_fingerprint(self.cwd) != expected:
            raise orch.RunError(f'{self.sid} worktree content changed after verification')

    def start_worker_phase(self, step, row, phase, *args, **kwargs):
        if self.parent._interrupted.is_set():
            raise KeyboardInterrupt
        if phase != 'impl':
            # An interrupted fix may have partially edited the verified files.
            self._check_content(self._retry_fix_sha256 or row.get('verify_sha256'))
        worker = super().start_worker_phase(step, row, phase, *args, **kwargs)
        self._retry_fix_sha256 = None
        return worker

    def wait_worker(self, row, tag, timeout, step=None):
        if step is not None:
            # Implementation, fix, review and child workers accept steer requests, with one full budget.
            if row.get('child_worker') or (row.get('max_rounds') and row.get('phase') == 'child'):
                # A steer request names the plan step; the child worker keeps its own tag.
                step = dict(step, step_id=self.sid)
            try:
                return super().wait_worker(row, tag, timeout, step=step)
            except orch.RunError as exc:
                if exc.code != 124:
                    raise
                store = orch.recover(self.run_id, row, **self._rt_kwargs())
                orch.cancel_worker(store)
                if self.parent._stopped(row) and store.read_state()['status'] == rt.CANCELLED:
                    row['retry_worker'] = self.parent._worktree_fingerprint(self.cwd)
                raise orch.RunError(f'{tag} timeout after {timeout}s', code=124)
        # Review/fix/child phases: poll so a coordinator interrupt can leave workers
        # detached and resumable rather than waiting for every worker timeout.
        deadline = time.monotonic() + timeout
        while not self.parent._interrupted.is_set():
            try:
                return super().wait_worker(row, tag, min(1, deadline - time.monotonic()))
            except orch.RunError as exc:
                if exc.code != 124:
                    raise
                if time.monotonic() < deadline:
                    continue
                store = orch.recover(self.run_id, row, **self._rt_kwargs())
                orch.cancel_worker(store)
                if self.parent._stopped(row) and store.read_state()['status'] == rt.CANCELLED:
                    row['retry_worker'] = self.parent._worktree_fingerprint(self.cwd)
                raise orch.RunError(f'{tag} timeout after {timeout}s', code=124)
        raise KeyboardInterrupt

    def _resume_cancelled(self, row):
        self._check_content(row['retry_worker'])
        # Go back only to the dispatch boundary for the confirmed cancelled attempt.
        phase = row['phase']
        if phase == 'child':
            row.update(child_waiting=False, child_worker_id='', status='RUNNING')
        elif phase == 'impl':
            if row.get('verify_fix_used'):
                raise orch.RunError(f'{self.sid} verification repair cancelled; refusing to relaunch')
            if not self.parent._check_launch(self.step):
                row.update(status='limit', error='')
                self.save()
                return False
            row['status'] = 'pending'
        elif phase == 'review':
            row.update(phase='impl', worker_id=row['impl_worker_id'], attempt_id=row['impl_attempt_id'])
        elif phase == 'fix':
            self._retry_fix_sha256 = row['retry_worker']
            row['fix_pending'] = True
        else:
            row['phase'] = 'fix'
        row.pop('retry_worker')
        return True

    def verify_step(self, step, row, *, allow_repair=False):
        phase = 'impl' if row['phase'] == 'impl' else f'fix-{self._cycle(row)}'
        if row.get('verify_done_phase') == phase:
            self._check_content(row.get('verify_sha256'))
            return
        if 'verify_pending_sha256' not in row:
            row['verify_pending_sha256'] = self.parent._worktree_fingerprint(self.cwd)
        expected = row['verify_pending_sha256']
        if step['verify_cmd'] is not None:
            first_verify = row.get('verify_rc') is None and not row.get('verify_interrupted')
            row.update(status='VERIFY_PENDING', verify_rc=None, verify_output='')
            self.save()
            with self.parent._verify_lock:
                if self.parent._interrupted.is_set():
                    raise KeyboardInterrupt
                self._check_content(expected)
                row.update(status='VERIFYING', verify_started=phase)
                self.save()
                try:
                    rc, output = orch.verify_worker(self, row, step, self.cwd, self._child_env(step['env']),
                                                    runner=self.parent._run_command)
                except KeyboardInterrupt:
                    # The stopped command may have rewritten files. Pin them for retry only.
                    row['verify_pending_sha256'] = self.parent._worktree_fingerprint(self.cwd)
                    self.save()
                    raise
                if rc in (0, 124):
                    row['verify_pending_sha256'] = self.parent._worktree_fingerprint(self.cwd)
                output = self.parent._redact_verify_text(step, output)
                retry = (allow_repair and first_verify and step['review'] and not self.parent._interrupted.is_set()
                         and self._queue_verify_fix(step, row, rc, output))
                row.update(status='RUNNING', verify_started=False, verify_rc=rc, verify_output=output)
                if retry:
                    self.save()
                    return
                if rc:
                    if phase == 'impl' and row.get('verify_fix_used'):
                        row['status'] = 'FAILED'
                    raise orch.RunError(f'{self.sid} verify_cmd failed (rc {rc}): {output[:200]}',
                                        code=124 if rc == 124 else 1)
        else:
            self._check_content(expected)
        row.update(verify_done_phase=phase, verify_sha256=row.pop('verify_pending_sha256'))
        self.save()

    def finish_step(self, step, row):
        if step['review'] and row['review_status'] != 'pass':
            raise orch.RunError(f'{self.sid} review not passed')
        self._check_content(row.get('verify_sha256'))
        super().finish_step(step, row)

    def execute(self, wt):
        parent, row, step = self.parent, self.row, self.step
        if parent._interrupted.is_set():
            return 1
        try:
            with parent._state_lock:
                info = parent._ensure_worktree(wt, self.sid, row, self.save)
            self.cwd = Path(info['path'])
            step['env'] = parent._setup_step(wt, info, step, row, self.save)
            if row['status'] in ('VERIFY_PENDING', 'VERIFYING'):
                if row.get('verify_started'):
                    row['verify_interrupted'] = True
                row.update(status='RUNNING', verify_started=False)
            if row.get('retry_worker') and not self._resume_cancelled(row):
                return 0
            row['error'] = ''
            if step.get('child'):
                if not child.run_rounds(self, step, row):
                    return 0
                step.update(provider=step['worker_provider'], thinking=step.get('worker_thinking'))
            self.run_step(step, row)
            return 0
        except orch._UsagePause:
            return 0
        except (Exception, KeyboardInterrupt) as exc:
            if isinstance(exc, KeyboardInterrupt):
                # Never publish a half-mutated phase on an interrupt.
                with parent._state_lock:
                    parent.state['steps'][self.sid]['error'] = 'KeyboardInterrupt'
                    parent.save()
                return 1
            message = str(exc) or type(exc).__name__
            timeout = isinstance(exc, TimeoutError) or getattr(exc, 'code', None) == 124
            if getattr(exc, 'status', None) == 'NEEDS_INPUT':
                row['status'] = 'NEEDS_INPUT'
            elif not timeout:
                row['status'] = 'FAILED'
            row['error'] = parent._redact_verify_text(step, message, mask_trailing=True)[:300]
            from . import bug_report
            with parent._state_lock:
                bug_report.remember_step_failure(parent, exc)
                parent._step_errors[self.sid] = row['error']
                self.save()
            return 124 if timeout else 1
        finally:
            with parent._state_lock:
                parent.steer_notes.extend(self.steer_notes)

