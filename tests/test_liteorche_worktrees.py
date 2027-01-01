from contextlib import redirect_stderr, redirect_stdout
import hashlib
import io
import json
import os
from pathlib import Path
import shutil
import stat
import subprocess
import sys
import tempfile
import textwrap
import threading
import time
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'skills' / 'orche-lite' / 'scripts'))

from liteorche import api, cli
from liteorche import orchestration as orch, parallel_run
from liteorche import runtime as rt
from liteorche import worktrees as wt
from liteorche.platform_compat import is_locked
from liteorche.providers.base import Capabilities, Event, ProviderAdapter
from liteorche.supervisor import run_supervisor



class FakeAdapter(ProviderAdapter):
    script = None
    live = False
    scope = 'command'

    @property
    def name(self):
        return 'fake'

    @property
    def capabilities(self):
        return Capabilities(
            supports_resume=True,
            supports_steer=True,
            supports_live_permission=type(self).live,
            supports_retry_approval=True,
            approval_scope=type(self).scope,
        )

    def build_launch_cmd(self, prompt, **options):
        cmd = [sys.executable, type(self).script]
        if options.get('live_permission'):
            cmd.append('--live')
        return cmd

    def build_resume_cmd(self, session_id, prompt, **options):
        return self.build_launch_cmd(prompt, **options) + ['--resume', session_id]

    def parse_line(self, line):
        payload = json.loads(line)
        kind = payload.get('kind')
        if kind == 'session':
            return [Event('SESSION_STARTED', {'session_id': payload['session_id']})]
        if kind == 'message':
            return [Event('MESSAGE', {'text': payload['text']})]
        if kind == 'completed':
            data = {k: v for k, v in payload.items() if k != 'kind'}
            return [Event('COMPLETED', data)]
        return [Event('MESSAGE', {'text': line})]

    def format_user_message(self, prompt):
        return json.dumps({'text': prompt})

    def format_permission_response(self, req_id, decision, updated_input=None):
        return '%s %s' % (decision.upper(), req_id)


class FakeLauncher:
    def __init__(self):
        self.threads = []
        self.errors = []
        self.permission_timeout = 300

    def __call__(self, python_exe, supervisor_script_or_module, config_path, store,
                 ready_timeout=10.0, env=None):
        config = json.loads(Path(config_path).read_text(encoding='utf-8'))
        adapter = FakeAdapter()
        attempt_id = config['attempt_id']

        def target():
            try:
                run_supervisor(
                    store, adapter, config['cmd'], config.get('prompt', ''),
                    config.get('cwd'), attempt_id,
                    usage_root=config.get('usage_root'),
                    provider_name=config.get('provider_name', ''),
                    model=config.get('model', ''),
                    poll_interval=0.02,
                    permission_timeout=self.permission_timeout,
                    live_permission=config.get('live_permission', False),
                )
            except BaseException as exc:  # pragma: no cover - surfaced by tests
                self.errors.append(exc)

        thread = threading.Thread(target=target, daemon=True)
        self.threads.append(thread)
        thread.start()
        deadline = time.monotonic() + ready_timeout
        while time.monotonic() < deadline:
            state = store.read_state()
            if state.get('attempt_id') == attempt_id and state.get('status') in (
                    rt.RUNNING, rt.WAITING_PERMISSION, rt.WAITING_INPUT, *rt.TERMINAL_STATES):
                break
            if not thread.is_alive():
                break
            time.sleep(0.01)
        return thread

    def wait_idle(self, timeout=5.0):
        deadline = time.monotonic() + timeout
        for thread in self.threads:
            remaining = max(0.0, deadline - time.monotonic())
            thread.join(timeout=remaining)
        alive = [t for t in self.threads if t.is_alive()]
        if alive:
            raise AssertionError('fake supervisor threads still running: %d' % len(alive))
        if self.errors:
            raise AssertionError('fake supervisor errors: %r' % (self.errors,))


class WorktreeTestBase(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.home = self.root / 'home'
        self.home.mkdir()
        env = patch.dict(os.environ, {'LITEORCHE_HOME': str(self.home)})
        env.start()
        self.addCleanup(env.stop)
        self.load_probes = orch.usage.load_and_run_usage_probes
        probes = patch.object(orch.usage, 'load_and_run_usage_probes', return_value=[])
        self.probes = probes.start()
        self.addCleanup(probes.stop)
        old_adapters = dict(orch.ADAPTERS)
        orch.ADAPTERS['fake'] = FakeAdapter
        self.addCleanup(lambda: (orch.ADAPTERS.clear(), orch.ADAPTERS.update(old_adapters)))
        FakeAdapter.live = False
        FakeAdapter.scope = 'command'
        self.launcher = FakeLauncher()
        launcher_patch = patch.object(orch, 'launch_detached_supervisor', self.launcher)
        launcher_patch.start()
        self.addCleanup(launcher_patch.stop)
        self.addCleanup(self._cleanup_threads)
        self._script_index = 0

    def _cleanup_threads(self):
        for thread in self.launcher.threads:
            thread.join(timeout=3.0)

    def _git(self, cwd, *args, check=True):
        env = {k: v for k, v in os.environ.items() if not k.upper().startswith('GIT_')}
        config = [] if args[0] == 'init' else [
            '-c', 'user.name=Test', '-c', 'user.email=test@example.com', '-c', 'commit.gpgsign=false']
        result = subprocess.run(['git', *config, *args], cwd=str(cwd), env=env,
                                capture_output=True, text=True)
        if check:
            self.assertEqual(result.returncode, 0, result.stderr)
        return result

    def _git_repo(self, name='repo'):
        if not shutil.which('git'):
            self.skipTest('git is required')
        repo = self.root / name
        repo.mkdir()
        self._git(repo, 'init', '-q')
        self._git(repo, 'config', 'user.name', 'Test')
        self._git(repo, 'config', 'user.email', 'test@example.com')
        self._git(repo, 'config', 'commit.gpgsign', 'false')
        (repo / 'shared.txt').write_text('line1\nline2\nline3\n', encoding='utf-8')
        (repo / 'a.txt').write_text('base\n', encoding='utf-8')
        (repo / 'b.txt').write_text('base\n', encoding='utf-8')
        (repo / 'other.txt').write_text('other\n', encoding='utf-8')
        self._git(repo, 'add', '-A')
        self._git(repo, 'commit', '-q', '-m', 'init')
        return repo

    def _head(self, repo):
        return self._git(repo, 'rev-parse', 'HEAD').stdout.strip()

    def _create(self, repo, run_id, step_id, base_sha=None, **kwargs):
        base_sha = base_sha or self._head(repo)
        wt_root = kwargs.pop('worktree_root', self.root / 'worktrees')
        return wt.create_worktree(repo, run_id, step_id, base_sha,
                                  worktree_root=wt_root, **kwargs)

    def _predicted(self, repo, base, edits, run_id='run-1'):
        infos = []
        for sid, files in edits.items():
            info = self._create(repo, run_id, sid, base)
            for rel, content in files.items():
                target = Path(info['path']) / rel
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_text(content, encoding='utf-8')
            infos.append(info)
        prediction = wt.predict_conflicts(repo, base, infos)
        return {
            'repo_root': str(repo),
            'base_sha': base,
            'worktrees': infos,
            'steps': {sid: {'status': 'DONE'} for sid in edits},
            'prediction': prediction,
            'merged_steps': [],
            'cleaned_steps': [],
        }

    def _object_snapshot(self, repo):
        objects = repo / '.git' / 'objects'
        snapshot = {}
        for path in sorted(objects.rglob('*')):
            if path.is_file():
                snapshot[str(path.relative_to(objects))] = (
                    path.stat().st_size,
                    hashlib.sha256(path.read_bytes()).hexdigest(),
                )
        return snapshot

    def _parallel_script(self, log, sleep=0.0):
        self._script_index += 1
        path = self.root / ('fake_parallel_%d.py' % self._script_index)
        template = textwrap.dedent('''
            import json, re, sys, time
            from pathlib import Path
            LOG = __LOG__
            SLEEP = __SLEEP__
            raw = sys.stdin.read()
            try:
                parsed = json.loads(raw)
                prompt = parsed.get('text', raw) if isinstance(parsed, dict) else str(parsed)
            except Exception:
                prompt = raw
            m = re.search(r'\\[STEP_ID:\\s*([^\\]]+)\\]', prompt)
            tag = m.group(1).strip() if m else 'unknown'
            def record(kind):
                with open(LOG, 'a', encoding='utf-8') as f:
                    f.write(kind + ' ' + tag + '\\n')
            def emit(obj):
                sys.stdout.write(json.dumps(obj, ensure_ascii=False) + '\\n')
                sys.stdout.flush()
            record('start')
            Path('step-' + tag + '.txt').write_text(tag + '\\n', encoding='utf-8')
            time.sleep(SLEEP)
            record('end')
            reply = ('ID: %s\\nStatus: done\\nVerification: pass\\nChanged: step-%s.txt\\n'
                     'Checks: ok\\nNotes: none') % (tag, tag)
            emit({'kind': 'session', 'session_id': 'sess-' + tag})
            emit({'kind': 'message', 'text': reply})
            emit({'kind': 'completed'})
        ''')
        source = template.replace('__LOG__', repr(str(log))).replace('__SLEEP__', repr(float(sleep)))
        path.write_text(source, encoding='utf-8')
        return path

    def _plan(self, steps, cwd, name='plan.json', **extra):
        doc = {'cwd': str(cwd), 'steps': steps}
        doc.update(extra)
        path = self.root / name
        path.write_text(json.dumps(doc), encoding='utf-8')
        return path

    def _pstep(self, sid, **overrides):
        step = {'step_id': sid, 'title': 'Task ' + sid, 'provider': 'fake',
                'brief': 'Implement ' + sid, 'allow': ['step-' + sid + '.txt']}
        step.update(overrides)
        return step

    def _capture(self, func, *args, **kwargs):
        out, err = io.StringIO(), io.StringIO()
        code = None
        with redirect_stdout(out), redirect_stderr(err):
            try:
                result = func(*args, **kwargs)
            except SystemExit as exc:
                code = exc.code
            else:
                if result is not None:
                    code = result
        return code, out.getvalue(), err.getvalue()

    def _out(self, text):
        sys.stdout.write(text + "\n")


class CreateAndLockTests(WorktreeTestBase):
    def test_git_uses_resolved_safe_git(self):
        completed = subprocess.CompletedProcess([], 0, stdout=b'', stderr=b'')
        with patch.object(wt, 'resolve_safe_executable', return_value='/safe/bin/git') as resolve, \
             patch.object(wt.subprocess, 'run', return_value=completed) as run:
            wt._git(self.root, 'status')
        resolve.assert_called_once_with('git', cwd=str(self.root))
        self.assertEqual(run.call_args[0][0][0], '/safe/bin/git')

    def test_create_worktree_at_fixed_base_with_branch_and_paths(self):
        repo = self._git_repo()
        base = self._head(repo)
        wt_root = self.root / 'wts'
        w1 = self._create(repo, 'run-1', 's1', base, worktree_root=wt_root)
        w2 = self._create(repo, 'run-1', 's2', base, worktree_root=wt_root)
        for info, sid in ((w1, 's1'), (w2, 's2')):
            self.assertEqual(info['step_id'], sid)
            self.assertEqual(info['branch'], 'liteorche/run-1/' + sid)
            self.assertEqual(info['base_sha'], base)
            path = Path(info['path'])
            self.assertTrue(path.is_dir())
            self.assertTrue((path / '.git').is_file())
            self.assertEqual(self._git(path, 'rev-parse', 'HEAD').stdout.strip(), base)
            self.assertEqual(self._git(path, 'symbolic-ref', '--short', 'HEAD').stdout.strip(),
                             info['branch'])
        listed = [line for line in self._git(repo, 'worktree', 'list', '--porcelain').stdout.splitlines()
                  if line.startswith('worktree ')]
        self.assertEqual(len(listed), 3)
        with self.assertRaises(wt.WorktreeError):
            wt.create_worktree(repo, 'run-1', 's1', base, worktree_root=wt_root)
        with self.assertRaises(wt.WorktreeError):
            wt.create_worktree(repo, 'run-1', 's3', 'not-a-sha', worktree_root=wt_root)

    def test_custom_root_isolates_runs(self):
        repo = self._git_repo()
        for run in ('first', 'second'):
            info = self._create(repo, run, 'same')
            self.assertEqual(Path(info['path']), self.root / 'worktrees' / run / 'same')

    def test_repo_lock_locks_and_releases(self):
        repo = self._git_repo()
        common = (repo / self._git(repo, 'rev-parse', '--git-common-dir').stdout.strip()).resolve()
        key = hashlib.sha256(os.fsencode(os.path.normcase(str(common)))).hexdigest()
        lock_path = rt.runtime_root() / 'locks' / (key + '.lock')
        self.assertFalse(lock_path.exists())
        with wt.repo_lock(repo):
            self.assertTrue(lock_path.exists())
            self.assertTrue(is_locked(lock_path))
        self.assertFalse(is_locked(lock_path))


class EnvAndSetupTests(WorktreeTestBase):
    def test_build_worktree_env_injects_and_blocks_sensitive_keys(self):
        worktree = {
            'step_id': 's1',
            'branch': 'liteorche/run-1/s1',
            'path': str(self.root / 'wt'),
            'base_sha': 'a' * 40,
        }
        env = wt.build_worktree_env(worktree, {'CUSTOM_VAR': 'yes'})
        self.assertEqual(env['LITEORCHE_WORKTREE_DIR'], worktree['path'])
        self.assertEqual(env['LITEORCHE_WORKTREE_BRANCH'], worktree['branch'])
        self.assertEqual(env['LITEORCHE_BASE_SHA'], worktree['base_sha'])
        self.assertEqual(env['LITEORCHE_STEP_ID'], 's1')
        self.assertEqual(env['CUSTOM_VAR'], 'yes')
        blocked = [
            'PATH', 'path', 'HOME', 'GIT_OBJECT_DIRECTORY', 'GIT_DIR', 'LITEORCHE_HOME',
            'LITEORCHE_WORKTREE_DIR', 'LD_PRELOAD', 'DYLD_LIBRARY_PATH', 'PYTHONPATH',
            'PYTHONHOME', 'SUDO_USER', 'NODE_OPTIONS', 'BASH_ENV', 'VIRTUAL_ENV',
        ]
        for key in blocked:
            with self.subTest(key=key):
                with self.assertRaises(wt.WorktreeError):
                    wt.build_worktree_env(worktree, {key: 'x'})
        invalid = [
            {'1BAD': 'x'}, {'A-B': 'x'}, {'': 'x'}, {'OK': 123}, {'OK': 'a\0b'}, {'OK': None},
        ]
        for extra in invalid:
            with self.subTest(extra=extra):
                with self.assertRaises(wt.WorktreeError):
                    wt.build_worktree_env(worktree, extra)

    def test_approve_and_send_preserve_only_step_env(self):
        repo = self._git_repo()
        info = self._create(repo, 'run', 'one')
        env = wt.build_worktree_env(info, {'CUSTOM_VAR': 'step'})
        parent = {key: 'parent' for key in ('GIT_DIR', 'GIT_WORK_TREE', 'GIT_INDEX_FILE',
                  'GIT_OBJECT_DIRECTORY', 'GIT_ALTERNATE_OBJECT_DIRECTORIES', 'GIT_COMMON_DIR')}
        launches = []

        def launch(exe, script, path, store, env=None):
            data = json.loads(Path(path).read_text(encoding='utf-8'))
            self.assertEqual(data['env'], step_env)
            self.assertEqual(env, step_env)
            # Parent environment, including GIT_*, must stay untouched.
            self.assertEqual({k: os.environ[k] for k in parent}, parent)
            status = rt.COMPLETED if launches else rt.RETRY_WITH_APPROVAL
            launches.append(data['attempt_id'])
            store.write_state(dict(status=status, attempt_id=launches[-1], session_id='session'))

        step_env = env
        with patch.dict(os.environ, parent), patch.object(orch, 'launch_detached_supervisor', launch):
            spec = dict(provider='fake', cwd=info['path'])
            worker = orch.dispatch('run', spec, 'task', {}, lambda: None, env=step_env)
            orch.approve(orch.lookup(worker), launches[0], launches[0], 'deny')
            orch.send(worker, 'again')
            self.assertEqual(len(launches), 3)
            self.assertEqual({k: os.environ[k] for k in parent}, parent)

    def test_run_setup_injects_isolated_env_and_runs_in_worktree(self):
        repo = self._git_repo()
        info = self._create(repo, 'run-1', 's1', self._head(repo))
        code = (
            'import json, os\n'
            'from pathlib import Path\n'
            'keys = ("LITEORCHE_WORKTREE_DIR", "LITEORCHE_WORKTREE_BRANCH", '
            '"LITEORCHE_BASE_SHA", "LITEORCHE_STEP_ID", "CUSTOM_VAR", "GIT_INDEX_FILE")\n'
            'Path("setup.out").write_text("ok\\n", encoding="utf-8")\n'
            'print(json.dumps({k: os.environ.get(k) for k in keys}))\n'
        )
        with patch.dict(os.environ, {'GIT_INDEX_FILE': str(self.root / 'host-index')}):
            result = wt.run_setup(info, [sys.executable, '-c', code],
                                  env={'CUSTOM_VAR': 'hello'})
        self.assertTrue(result['ran'])
        self.assertEqual(result['returncode'], 0)
        data = json.loads(result['output'].strip().splitlines()[-1])
        self.assertEqual(data['LITEORCHE_WORKTREE_DIR'], info['path'])
        self.assertEqual(data['LITEORCHE_WORKTREE_BRANCH'], info['branch'])
        self.assertEqual(data['LITEORCHE_BASE_SHA'], info['base_sha'])
        self.assertEqual(data['LITEORCHE_STEP_ID'], 's1')
        self.assertEqual(data['CUSTOM_VAR'], 'hello')
        self.assertIsNone(data['GIT_INDEX_FILE'])
        self.assertTrue((Path(info['path']) / 'setup.out').is_file())

        skipped = wt.run_setup({'path': str(self.root / 'missing')}, None)
        self.assertEqual(skipped, {'ran': False, 'returncode': 0, 'output': ''})

    def test_setup_and_verify_stop_grandchildren_on_timeout(self):
        repo = self._git_repo()
        info = self._create(repo, 'timeout', 's1', self._head(repo))
        directory = Path(info['path'])
        child = ("from pathlib import Path; import time; Path('started').touch(); "
                 "time.sleep(1.5); Path('survived').touch()")
        cmd = [sys.executable, '-c', 'import subprocess,sys,time; '
               'subprocess.Popen([sys.executable, "-c", %r]); time.sleep(10)' % child]
        for action in ('setup', 'verify'):
            with self.subTest(action=action):
                if action == 'setup':
                    with self.assertRaisesRegex(wt.WorktreeError, 'timed out'):
                        wt.run_setup(info, cmd, timeout=1)
                else:
                    self.assertEqual(orch.run_verify(cmd, directory, timeout=1)[0], 124)
                self.assertTrue((directory / 'started').is_file())
                (directory / 'started').unlink()
                time.sleep(1)
                self.assertFalse((directory / 'survived').exists())

    def test_run_setup_failure_timeout_and_blocked_env(self):
        repo = self._git_repo()
        info = self._create(repo, 'run-1', 's1', self._head(repo))
        with self.assertRaises(wt.WorktreeError) as ctx:
            wt.run_setup(info, [sys.executable, '-c',
                                'import sys; print("setup boom"); sys.exit(3)'])
        self.assertIn('3', str(ctx.exception))
        self.assertIn('setup boom', str(ctx.exception))

        started = time.monotonic()
        with self.assertRaises(wt.WorktreeError) as ctx:
            wt.run_setup(info, [sys.executable, '-c', 'import time; time.sleep(10)'], timeout=1)
        self.assertIn('timed out', str(ctx.exception))
        self.assertLess(time.monotonic() - started, 8)

        with self.assertRaises(wt.WorktreeError):
            wt.run_setup(info, [str(self.root / 'no-such-executable')])
        with self.assertRaises(wt.WorktreeError):
            wt.run_setup(info, [sys.executable, '-c', 'pass'], env={'GIT_DIR': 'x'})


class SnapshotAndPredictionTests(WorktreeTestBase):
    def test_snapshot_worktree_tree_includes_tracked_and_untracked_changes(self):
        repo = self._git_repo()
        base = self._head(repo)
        info = self._create(repo, 'run-1', 's1', base)
        path = Path(info['path'])
        (path / 'a.txt').write_text('changed\n', encoding='utf-8')
        (path / 'new.txt').write_text('new\n', encoding='utf-8')
        with tempfile.TemporaryDirectory() as tmp:
            tree = wt.snapshot_worktree_tree(path, temp_dir=Path(tmp))
            self.assertRegex(tree, r'^[0-9a-f]{40,64}$')
            base_tree = self._git(repo, 'rev-parse', base + '^{tree}').stdout.strip()
            self.assertNotEqual(tree, base_tree)
            env = {k: v for k, v in os.environ.items() if not k.upper().startswith('GIT_')}
            env['GIT_OBJECT_DIRECTORY'] = str(Path(tmp) / 'objects')
            diff = subprocess.run(
                ['git', 'diff', '--name-only', base, tree, '--'],
                cwd=str(path), env=env, capture_output=True, text=True, check=True,
            ).stdout.split()
            self.assertEqual(sorted(diff), ['a.txt', 'new.txt'])

    def test_predict_no_conflict_and_objects_untouched(self):
        repo = self._git_repo()
        base = self._head(repo)
        w1 = self._create(repo, 'run-1', 's1', base)
        w2 = self._create(repo, 'run-1', 's2', base)
        (Path(w1['path']) / 'a.txt').write_text('s1\n', encoding='utf-8')
        (Path(w2['path']) / 'b.txt').write_text('s2\n', encoding='utf-8')
        before = self._object_snapshot(repo)
        prediction = wt.predict_conflicts(repo, base, [w1, w2])
        after = self._object_snapshot(repo)
        self.assertEqual(before, after)
        self.assertFalse(prediction['has_conflicts'])
        self.assertEqual(prediction['conflicts'], [])
        if wt.supports_merge_tree_write_tree(repo):
            self.assertRegex(prediction['predicted_tree_sha'], r'^[0-9a-f]{40,64}$')
        else:
            self.assertIsNone(prediction['predicted_tree_sha'])
        self.assertEqual(prediction['base_sha'], base)
        self.assertEqual(prediction['worktrees']['s1']['changed_files'], ['a.txt'])
        self.assertEqual(prediction['worktrees']['s2']['changed_files'], ['b.txt'])
        if wt.supports_merge_tree_write_tree(repo):
            self.assertEqual(prediction['method'], 'merge-tree')
        else:
            self.assertEqual(prediction['method'], 'fallback_overlap')

    def test_predict_three_worktrees_collects_all_pairs(self):
        repo = self._git_repo()
        state = self._predicted(repo, self._head(repo),
                                {step: {'a.txt': step + '\n'} for step in ('a', 'b', 'c')})
        prediction = state['prediction']
        self.assertIsNone(prediction['predicted_tree_sha'])
        self.assertEqual([item['steps'] for item in prediction['conflicts']],
                         [['a', 'b'], ['a', 'c'], ['b', 'c']])
        for conflict in prediction['conflicts']:
            self.assertEqual(conflict['files'], ['a.txt'])

    def test_predict_detects_three_way_conflict_and_objects_untouched(self):
        repo = self._git_repo()
        base = self._head(repo)
        w1 = self._create(repo, 'run-1', 's1', base)
        w2 = self._create(repo, 'run-1', 's2', base)
        (Path(w1['path']) / 'shared.txt').write_text('line1\nLEFT\nline3\n', encoding='utf-8')
        (Path(w2['path']) / 'shared.txt').write_text('line1\nRIGHT\nline3\n', encoding='utf-8')
        before = self._object_snapshot(repo)
        prediction = wt.predict_conflicts(repo, base, [w1, w2])
        after = self._object_snapshot(repo)
        self.assertEqual(before, after)
        self.assertTrue(prediction['has_conflicts'])
        self.assertTrue(prediction['conflicts'])
        files = [name for conflict in prediction['conflicts'] for name in conflict['files']]
        self.assertIn('shared.txt', files)
        if wt.supports_merge_tree_write_tree(repo):
            self.assertEqual(prediction['method'], 'merge-tree')
            self.assertIn('Three-way', prediction['conflicts'][0]['detail'])
        else:
            self.assertEqual(prediction['method'], 'fallback_overlap')

    def test_force_fallback_detects_overlap_and_warns(self):
        repo = self._git_repo()
        base = self._head(repo)
        w1 = self._create(repo, 'run-1', 's1', base)
        w2 = self._create(repo, 'run-1', 's2', base)
        (Path(w1['path']) / 'shared.txt').write_text('LEFT\nline2\nline3\n', encoding='utf-8')
        (Path(w2['path']) / 'shared.txt').write_text('line1\nline2\nRIGHT\n', encoding='utf-8')
        prediction = wt.predict_conflicts(repo, base, [w1, w2], force_fallback=True)
        self.assertEqual(prediction['method'], 'fallback_overlap')
        self.assertTrue(prediction['warning'])
        self.assertTrue(prediction['has_conflicts'])
        files = [name for conflict in prediction['conflicts'] for name in conflict['files']]
        self.assertIn('shared.txt', files)
        self.assertIsNone(prediction['predicted_tree_sha'])


class ApprovalMergeCleanTests(WorktreeTestBase):
    def test_merge_requires_every_selected_step_done(self):
        repo = self._git_repo()
        state = self._predicted(repo, self._head(repo), {'s1': {}, 's2': {'b.txt': 'new'}})
        for status in ('FAILED', 'RUNNING', 'NEEDS_INPUT', 'CANCELLED', 'pending'):
            state['steps']['s2']['status'] = status
            for approve in (False, True):
                with self.assertRaisesRegex(wt.WorktreeError, 'DONE'):
                    wt.merge_worktrees(repo, state, approve=approve)
        self.assertEqual((repo / 'b.txt').read_text(), 'base\n')

    def test_sequential_merge_refuses_extra_index_changes(self):
        repo = self._git_repo()
        state = self._predicted(repo, self._head(repo),
                                {'s1': {'a.txt': 'first'}, 's2': {'b.txt': 'second'}})
        wt.merge_worktrees(repo, state, approve=True, step_ids=['s1'])
        (repo / 'other.txt').write_text('unrelated')
        self._git(repo, 'add', 'other.txt')
        with self.assertRaisesRegex(wt.WorktreeError, 'Drift'):
            wt.merge_worktrees(repo, state, approve=True, commit=True)

    def test_merge_dry_run_makes_no_changes(self):
        repo = self._git_repo()
        base = self._head(repo)
        state = self._predicted(repo, base, {'s1': {'a.txt': 'merged\n'}})
        head_before = self._head(repo)
        status_before = self._git(repo, 'status', '--porcelain').stdout
        index_before = (repo / '.git' / 'index').read_bytes()
        result = wt.merge_worktrees(repo, state, approve=False)
        self.assertFalse(result['approved'])
        self.assertFalse(result['applied'])
        self.assertEqual(result['drift'], [])
        self.assertEqual(self._head(repo), head_before)
        self.assertEqual(self._git(repo, 'status', '--porcelain').stdout, status_before)
        self.assertEqual((repo / '.git' / 'index').read_bytes(), index_before)
        self.assertEqual((repo / 'a.txt').read_text(encoding='utf-8'), 'base\n')
        worktree_path = Path(state['worktrees'][0]['path'])
        self.assertEqual((worktree_path / 'a.txt').read_text(encoding='utf-8'), 'merged\n')

    def test_merge_approve_applies_without_commit(self):
        repo = self._git_repo()
        base = self._head(repo)
        state = self._predicted(repo, base, {'s1': {'a.txt': 'merged\n'}})
        result = wt.merge_worktrees(repo, state, approve=True)
        self.assertTrue(result['approved'])
        self.assertTrue(result['applied'])
        self.assertEqual(result['merged_steps'], ['s1'])
        self.assertEqual((repo / 'a.txt').read_text(encoding='utf-8'), 'merged\n')
        self.assertEqual(self._head(repo), base)
        self.assertIn('a.txt', self._git(repo, 'diff', '--cached', '--name-only').stdout)

    def test_merge_rejects_main_head_drift(self):
        repo = self._git_repo()
        base = self._head(repo)
        state = self._predicted(repo, base, {'s1': {'a.txt': 'merged\n'}})
        (repo / 'drift.txt').write_text('drift\n', encoding='utf-8')
        self._git(repo, 'add', 'drift.txt')
        self._git(repo, 'commit', '-q', '-m', 'drift')
        with self.assertRaises(wt.WorktreeError) as ctx:
            wt.merge_worktrees(repo, state, approve=True)
        self.assertIn('Drift', str(ctx.exception))
        self.assertEqual((repo / 'a.txt').read_text(encoding='utf-8'), 'base\n')

    def test_merge_rejects_worktree_drift(self):
        repo = self._git_repo()
        base = self._head(repo)
        state = self._predicted(repo, base, {'s1': {'a.txt': 'merged\n'}})
        worktree_path = Path(state['worktrees'][0]['path'])
        (worktree_path / 'a.txt').write_text('changed again\n', encoding='utf-8')
        with self.assertRaises(wt.WorktreeError) as ctx:
            wt.merge_worktrees(repo, state, approve=True)
        self.assertIn('Drift', str(ctx.exception))
        self.assertEqual((repo / 'a.txt').read_text(encoding='utf-8'), 'base\n')

    def test_merge_rejects_conflicting_prediction(self):
        repo = self._git_repo()
        base = self._head(repo)
        state = self._predicted(repo, base, {
            's1': {'shared.txt': 'line1\nLEFT\nline3\n'},
            's2': {'shared.txt': 'line1\nRIGHT\nline3\n'},
        })
        self.assertTrue(state['prediction']['has_conflicts'])
        with self.assertRaises(wt.WorktreeError):
            wt.merge_worktrees(repo, state, approve=True)
        self.assertEqual((repo / 'shared.txt').read_text(encoding='utf-8'),
                         'line1\nline2\nline3\n')

    def test_clean_refuses_unstopped_step_lock_and_live_pid_even_with_force(self):
        repo = self._git_repo()
        state = self._predicted(repo, self._head(repo), {'s1': {}})
        state['run_id'] = 'run-1'
        row = state['steps']['s1']
        store = rt.WorkerStore(None, 'run-1', 'worker')
        row['worker_id'] = 'worker'

        def refuse():
            for force in (False, True):
                with self.assertRaisesRegex(wt.WorktreeError, 'stop not confirmed'):
                    wt.clean_worktrees(repo, state, approve=True, force=force)
                self.assertTrue(Path(state['worktrees'][0]['path']).exists())
                self.assertFalse(state['cleaned_steps'])

        store.write_state(dict(status=rt.COMPLETED))
        for row['status'] in ('pending', 'launching', 'RUNNING', 'NEEDS_INPUT'):
            refuse()
        row['status'] = 'DONE'
        for lock in (store.lock_path, store.worker_dir / 'dispatch.lock'):
            with orch.acquire_lock(lock):
                refuse()
        store.write_state(dict(status=rt.RUNNING))
        refuse()
        store.write_state(dict(status=rt.COMPLETED, pid=os.getpid()))
        refuse()

    def test_clean_rechecks_later_target_after_checkpoint(self):
        repo = self._git_repo()
        state = self._predicted(repo, self._head(repo), {'a': {}, 'b': {'a.txt': 'merged'}})
        wt.merge_worktrees(repo, state, approve=True)
        later = Path(state['worktrees'][1]['path']) / 'a.txt'
        with self.assertRaisesRegex(wt.WorktreeError, 'Unmerged'):
            wt.clean_worktrees(repo, state, approve=True, save=lambda: later.write_text('new'))
        self.assertEqual(state['cleaned_steps'], ['a'])
        self.assertEqual(later.read_text(), 'new')

    def test_clean_dry_run_unmerged_protection_and_force(self):
        repo = self._git_repo()
        base = self._head(repo)
        state = self._predicted(repo, base, {'s1': {'a.txt': 'changed\n'}})
        worktree_path = Path(state['worktrees'][0]['path'])
        dry = wt.clean_worktrees(repo, state, approve=False)
        self.assertFalse(dry['approved'])
        self.assertFalse(dry['cleaned'])
        self.assertTrue(worktree_path.exists())
        self.assertIn('liteorche/run-1/s1',
                      self._git(repo, 'branch', '--list').stdout)
        with self.assertRaises(wt.WorktreeError) as ctx:
            wt.clean_worktrees(repo, state, approve=True)
        self.assertIn('Unmerged', str(ctx.exception))
        self.assertTrue(worktree_path.exists())
        forced = wt.clean_worktrees(repo, state, approve=True, force=True)
        self.assertTrue(forced['cleaned'])
        self.assertEqual(forced['cleaned_steps'], ['s1'])
        self.assertFalse(worktree_path.exists())
        self.assertNotIn('liteorche/run-1/s1',
                         self._git(repo, 'branch', '--list').stdout)

    def test_clean_after_approved_merge_succeeds_without_force(self):
        repo = self._git_repo()
        base = self._head(repo)
        state = self._predicted(repo, base, {'s1': {'a.txt': 'merged\n'}})
        worktree_path = Path(state['worktrees'][0]['path'])
        merged = wt.merge_worktrees(repo, state, approve=True)
        self.assertTrue(merged['applied'])
        state['merged_steps'] = merged['merged_steps']
        cleaned = wt.clean_worktrees(repo, state, approve=True)
        self.assertTrue(cleaned['cleaned'])
        self.assertEqual(cleaned['cleaned_steps'], ['s1'])
        self.assertFalse(worktree_path.exists())
        self.assertNotIn('liteorche/run-1/s1',
                         self._git(repo, 'branch', '--list').stdout)


    def test_clean_step_finds_worktree_excluded_from_prediction(self):
        repo = self._git_repo()
        state = self._predicted(repo, self._head(repo),
                                {'s1': {'x.txt': 'one'}, 's2': {'y.txt': 'two'}})
        state['prediction']['worktrees'].pop('s1')
        state['steps']['s1']['status'] = 'FAILED'
        dry = wt.clean_worktrees(repo, state, approve=False, step_ids=['s1'])
        self.assertEqual([item['step_id'] for item in dry['targets']], ['s1'])
        cleaned = wt.clean_worktrees(repo, state, approve=True, force=True,
                                     step_ids=['s1'])
        self.assertEqual(cleaned['cleaned_steps'], ['s1'])
        self.assertIn('s1', state['cleaned_steps'])


class ParallelRunTests(WorktreeTestBase):
    def test_parallel_run_uses_orchestration_git_boundary(self):
        repo = self._git_repo()
        plan = self._plan([self._pstep('s1')], repo)
        head = self._head(repo)
        calls = []
        with patch.object(orch, 'in_git_repo',
                          side_effect=lambda *a, **k: calls.append('in') or True), \
             patch.object(orch, 'git_root',
                          side_effect=lambda *a, **k: calls.append('root') or str(repo)), \
             patch.object(orch, 'git_head',
                          side_effect=lambda *a, **k: calls.append('head') or head):
            run = parallel_run.ParallelRun(plan, self.root / 'state-boundary', 'boundary')
        self.assertEqual(calls, ['in', 'root', 'head'])
        self.assertEqual(run.base_sha, head)
        for name in ('check_files', 'git_head', 'git_root', 'in_git_repo', 'staged_entries'):
            self.assertFalse(hasattr(parallel_run, name), name)

    def test_parallel_budget_pauses_after_first_launch_and_resumes(self):
        repo = self._git_repo()
        log = self.root / 'events'
        FakeAdapter.script = str(self._parallel_script(log))
        config = {'settings': {'budget': {'providers': {'fake': {'5h': {'tokens': 10}}}}}}
        (self.home / 'profiles.json').write_text(json.dumps(config), encoding='utf-8')
        ledger = self.home / 'usage'
        ledger.mkdir()
        record = ledger / 'usage.json'
        usage = dict(provider='fake', ended_at=time.time(), input_tokens=8, output_tokens=2)
        setup = [sys.executable, '-c', 'import pathlib, sys; pathlib.Path(sys.argv[1]).write_text(sys.argv[2])',
                 str(record), json.dumps(usage)]
        plan = self._plan([self._pstep('first', setup_cmd=setup), self._pstep('second')], repo)
        state = self.root / 'state'
        args = ['run-parallel', '--plan', str(plan), '--state', str(state)]
        code, out, err = self._capture(cli.main, args)
        self.assertEqual(code, 0, out + err)
        self.assertIn('STATUS: limit', out)
        self.assertIn('budget reached', out)
        self.assertIn('not a hard cap', out)
        self.assertNotIn('completed', out)
        self.assertIn('second pending', out)
        self.assertEqual(log.read_text().splitlines(), ['start first', 'end first'])
        code, out, err = self._capture(cli.main, ['status', str(state)])
        self.assertEqual(code, 0, err)
        self.assertIn('STATUS: limit', out)
        self.assertIn('budget reached', out)
        record.unlink()
        code, out, err = self._capture(cli.main, args)
        self.assertEqual(code, 0, out + err)
        self.assertIn('second DONE', out)
        self.assertEqual(log.read_text().splitlines(), ['start first', 'end first', 'start second', 'end second'])
        self.assertNotIn('limit_reason', json.loads(state.read_text(encoding='utf-8')))

    def test_parallel_default_quota_warns_once_then_refreshes_at_interval(self):
        plan = self._plan([self._pstep(s) for s in ('a', 'b', 'c')], self._git_repo(), max_parallel=1)
        config = {'settings': {'budget': {'check_interval_minutes': 2}}}
        (self.home / 'profiles.json').write_text(json.dumps(config), encoding='utf-8')
        self.probes.side_effect = [[dict(provider='fake', status='error', error='timeout')],
                                   [dict(provider='fake', status='ok', remaining_percent=10)]]
        run = orch.ParallelRun(plan, self.root / 'state')
        with patch.object(orch, 'time', wraps=time) as clock:
            clock.monotonic.return_value = 0

            def start(wt, step, row):
                row['status'] = 'DONE'
                clock.monotonic.return_value = 119 if step['step_id'] == 'a' else 120

            with patch.object(run, '_start_step', side_effect=start):
                self.assertEqual(run.execute(), 0)
        self.assertEqual(self.probes.call_count, 2)
        self.assertEqual(run.last_output.count('quota lookup failed'), 1)
        self.assertIn('limit 90%', run.state['limit_reason'])
        self.assertEqual(run.state['steps']['c']['status'], 'pending')

    def test_parallel_quota_validation_and_isolated_probe_home(self):
        plan = dict(cwd=str(self._git_repo()), steps=[self._pstep('first')])
        state = self.root / 'state'
        for bad in (False, True, 0, -1, 101, '50', None):
            with self.subTest(max_usage=bad), self.assertRaisesRegex(ValueError, 'max_usage'):
                orch.ParallelRun(dict(plan, max_usage=bad), state)
        with patch.object(orch.usage, 'load_and_run_usage_probes', self.load_probes), \
                patch.object(orch.usage, 'read_codex_local_quota', return_value=[]) as codex, \
                patch.object(orch.usage, 'read_claude_local_quota', return_value=[]) as claude, \
                patch.object(orch.ParallelRun, '_start_step') as launch:
            result = api.run_parallel(dict(plan, max_usage=80.5), state, home=self.home)
        codex.assert_called_once_with(self.home / '.liteorche' / '.codex')
        claude.assert_called_once_with(self.home / '.liteorche' / '.claude')
        launch.assert_not_called()
        self.assertEqual(result['status'], 'limit')
        self.assertEqual(result['limit_reason'], 'fake quota data missing')
        self.assertEqual(result['steps'][0]['status'], 'pending')

    def test_done_requires_confirmed_stop_and_successful_prediction(self):
        repo = self._git_repo()
        plan = self._plan([self._pstep('a')], repo)
        run = orch.ParallelRun(plan, self.root / 'state', 'stop')
        run.state['steps']['a']['status'] = 'DONE'
        with patch.object(run, '_stopped', return_value=False), patch.object(wt, 'predict_conflicts') as predict:
            self.assertEqual(self._capture(run.execute)[0], 1)
            predict.assert_not_called()
        with patch.object(wt, 'predict_conflicts', side_effect=wt.WorktreeError('preview failed')):
            self.assertEqual(self._capture(run.execute)[0], 1)
            self.assertEqual(run.state['prediction']['error'], 'preview failed')

    def test_step_timeouts_cancel_before_prediction_and_keep_queue_running(self):
        repo = self._git_repo()
        script = self._parallel_script(self.root / 'events')
        script.write_text(script.read_text().replace('time.sleep(SLEEP)',
                                                    "time.sleep(15 if tag == 'slow' else .2)"))
        FakeAdapter.script = str(script)
        plan = self._plan([self._pstep('slow', timeout=1), self._pstep('next', timeout=5)],
                          repo, max_parallel=1)
        run = orch.ParallelRun(plan, self.root / 'state', 'timeouts', timeout=1)
        predict = wt.predict_conflicts

        def stopped_prediction(*args):
            self.launcher.wait_idle(timeout=.1)
            row = run.state['steps']['slow']
            self.assertEqual(orch.recover(run.run_id, row).read_state()['status'], rt.CANCELLED)
            return predict(*args)

        with patch.object(wt, 'predict_conflicts', side_effect=stopped_prediction):
            self.assertEqual(self._capture(run.execute, 1)[0], 124)
        self.assertIn('worktrees', run.state['prediction'])
        self.assertEqual(run.state['steps']['slow']['status'], 'FAILED')
        self.assertEqual(run.state['steps']['next']['status'], 'DONE')

    def test_repredict_after_clean_preserves_merged_snapshot(self):
        repo = self._git_repo()
        plan = self._plan([self._pstep('s1'), self._pstep('s2')], repo)
        path = self.root / 'state'
        run = orch.ParallelRun(plan, path, 'partial')
        run.state.update(self._predicted(repo, run.base_sha, {
            's1': {'step-s1.txt': 'one'}, 's2': {'step-s2.txt': 'two'}}))
        snapshot = run.state['prediction']['worktrees']['s1']
        wt.merge_worktrees(repo, run.state, approve=True, step_ids=['s1'])
        wt.clean_worktrees(repo, run.state, approve=True, step_ids=['s1'])
        run.save()
        resumed = orch.ParallelRun(plan, path)
        self.assertEqual(self._capture(resumed.execute)[0], 0)
        self.assertEqual(resumed.state['prediction']['worktrees']['s1'], snapshot)
        result = wt.merge_worktrees(repo, resumed.state, approve=True)
        self.assertEqual(result['merged_steps'], ['s2'])

    def test_snapshot_error_fails_only_that_step_and_other_still_merges(self):
        repo = self._git_repo()
        plan = self._plan([self._pstep('s1'), self._pstep('s2')], repo)
        path = self.root / 'state'
        run = orch.ParallelRun(plan, path, 'snapfail')
        run.state.update(self._predicted(repo, run.base_sha, {
            's1': {'step-s1.txt': 'one'}, 's2': {'step-s2.txt': 'two'}}))
        run.save()
        bad = Path(run.state['worktrees'][0]['path'])
        original = wt.snapshot_worktree_tree

        def snapshot(worktree_path, **kwargs):
            if Path(worktree_path) == bad:
                raise wt.WorktreeError('git add failed: bad worktree')
            return original(worktree_path, **kwargs)

        resumed = orch.ParallelRun(plan, path)
        with patch.object(wt, 'snapshot_worktree_tree', side_effect=snapshot):
            self.assertEqual(self._capture(resumed.execute)[0], 1)
        self.assertEqual(resumed.state['steps']['s1']['status'], 'FAILED')
        self.assertIn('bad worktree', resumed.state['steps']['s1']['error'])
        self.assertEqual(resumed.state['steps']['s2']['status'], 'DONE')
        self.assertNotIn('s1', resumed.state['prediction']['worktrees'])
        self.assertIn('s2', resumed.state['prediction']['worktrees'])
        merged = wt.merge_worktrees(repo, resumed.state, approve=True)
        self.assertEqual(merged['merged_steps'], ['s2'])

    def test_expired_retry_waits_and_resumes_after_approval(self):
        repo = self._git_repo()
        plan = self._plan([self._pstep('a', timeout=1)], repo)
        path = self.root / 'state'
        run = orch.ParallelRun(plan, path, 'expired')
        info = wt.create_worktree(repo, run.run_id, 'a', run.base_sha,
                                  worktree_root=run.worktree_root, branch_prefix=run.branch_prefix)
        run.state['worktrees'].append(info)
        run.state['steps']['a']['worktree_path'] = str(info['path'])
        store = rt.WorkerStore(None, run.run_id, 'worker')
        store.write_state(dict(status=rt.RETRY_WITH_APPROVAL, attempt_id='first', returncode=1))
        run.state['steps']['a'].update(status='NEEDS_INPUT', worker_id='worker', started_at_epoch=0)
        with patch.object(orch, 'cancel_worker') as cancel:
            self.assertEqual(self._capture(run.execute)[0], 1)
            cancel.assert_not_called()
        self.assertEqual(run.state['steps']['a']['status'], 'NEEDS_INPUT')
        self.assertIsNone(run.state['prediction'])
        (Path(info['path']) / 'step-a.txt').write_text('approved')
        store.write_state(dict(status=rt.COMPLETED, attempt_id='approved', returncode=0))
        resumed = orch.ParallelRun(plan, path)
        reply = 'ID: a\nStatus: done\nVerification: pass\nChanged: step-a.txt\nChecks: ok\nNotes: none'
        with patch.object(orch, 'extract_reply', return_value=reply):
            self.assertEqual(self._capture(resumed.execute)[0], 0)
        self.assertEqual(resumed.state['steps']['a']['status'], 'DONE')
        self.assertIn('worktrees', resumed.state['prediction'])

    def test_user_cancel_while_waiting_allows_prediction(self):
        repo = self._git_repo()
        plan = self._plan([self._pstep('a', timeout=1)], repo)
        path = self.root / 'state'
        run = orch.ParallelRun(plan, path, 'cancelled')
        store = rt.WorkerStore(None, run.run_id, 'worker')
        store.write_state(dict(status=rt.WAITING_INPUT, attempt_id='first'))
        run.state['steps']['a'].update(status='NEEDS_INPUT', worker_id='worker', started_at_epoch=0)
        self.assertEqual(self._capture(run.execute)[0], 1)
        self.assertEqual(run.state['steps']['a']['status'], 'NEEDS_INPUT')
        orch.cancel_worker(store)
        resumed = orch.ParallelRun(plan, path)
        self.assertEqual(self._capture(resumed.execute)[0], 1)
        self.assertEqual(resumed.state['steps']['a']['status'], 'FAILED')
        self.assertEqual(resumed.state['steps']['a']['error'], rt.CANCELLED)
        self.assertIn('worktrees', resumed.state['prediction'])

    def test_approved_worker_gets_fresh_timeout(self):
        repo = self._git_repo()
        plan = self._plan([self._pstep('a', timeout=30)], repo)
        run = orch.ParallelRun(plan, self.root / 'state', 'approved')
        row = run.state['steps']['a']
        row.update(status='NEEDS_INPUT', worker_id='worker', started_at_epoch=0)
        store = rt.WorkerStore(None, run.run_id, 'worker')
        store.write_state(dict(status=rt.RUNNING, attempt_id='first'))
        states = [store.read_state(), dict(status=rt.WAITING_INPUT, attempt_id='first')]
        with patch.object(orch, 'current', side_effect=states), patch.object(orch, 'cancel_worker') as cancel:
            self.assertEqual(self._capture(run.execute)[0], 1)
            cancel.assert_not_called()
        self.assertGreater(row['started_at_epoch'], 0)
        self.assertEqual(row['status'], 'NEEDS_INPUT')

    def test_limit_with_waiting_step_keeps_both_next_actions(self):
        plan = self._plan([self._pstep('a'), self._pstep('b')], self._git_repo(), max_parallel=2)
        run = orch.ParallelRun(plan, self.root / 'state')
        run.state['steps']['a']['status'] = 'NEEDS_INPUT'
        self.probes.return_value = [dict(provider='fake', status='ok', remaining_percent=5)]
        with patch.object(run, '_observe_step'):
            code, out, err = self._capture(run.execute, out=self._out)
        self.assertEqual(code, 1, err)
        self.assertIn('STATUS: limit', out)
        last = out.strip().splitlines()[-1]
        self.assertTrue(last.startswith('NEXT:'))
        self.assertIn('show each request to the user', last)
        self.assertIn('run approve', last)
        self.assertIn('rerun the same command and state when the limit clears', last)

    def test_input_holds_slot_and_is_observed_on_resume(self):
        repo = self._git_repo()
        plan = self._plan([self._pstep('a'), self._pstep('b')], repo, max_parallel=1)
        state = self.root / 'state'
        run = orch.ParallelRun(plan, state, 'resume')
        run.state['steps']['a']['status'] = 'NEEDS_INPUT'
        run.save()
        with patch.object(run, '_observe_step') as observe, patch.object(run, '_start_step') as start:
            self.assertEqual(self._capture(run.execute)[0], 1)
            observe.assert_called_once()
            start.assert_not_called()
            self.assertIsNone(run.state['prediction'])
        run = orch.ParallelRun(plan, state)
        events = []

        def finish(step, row):
            events.append(step['step_id'])
            row['status'] = 'DONE'

        with patch.object(run, '_observe_step', finish), patch.object(
                run, '_start_step', lambda wt, step, row: finish(step, row)):
            self.assertEqual(self._capture(run.execute)[0], 0)
        self.assertEqual(events, ['a', 'b'])

    def test_parallel_verify_validation_and_dry_run(self):
        repo = self._git_repo()
        for index, bad in enumerate(('', [], [1], ['ok', ''])):
            plan = self._plan([self._pstep('s1', verify_cmd=bad)], repo,
                              'bad_verify_%d.json' % index)
            with self.assertRaises(orch.RunError) as ctx:
                orch.ParallelRun(plan, self.root / ('bad_v_%d.json' % index), 'bad')
            self.assertEqual(ctx.exception.code, 2)
            self.assertIn('verify_cmd', str(ctx.exception))
            plan = self._plan([self._pstep('s1')], repo, merge_verify_cmd=bad)
            with self.assertRaisesRegex(orch.RunError, 'merge_verify_cmd'):
                orch.ParallelRun(plan, self.root / 'invalid.json')
        verify = [sys.executable, '-c', 'pass']
        plan = self._plan([self._pstep('s1', verify_cmd=verify)], repo, 'verify_plan.json',
                          merge_verify_cmd='git status')
        run = orch.ParallelRun(plan, self.root / 'dry_verify.json', 'rdryv')
        text = run.dry_run()
        self.assertIn('STEP | PROFILE | BRANCH | SETUP | VERIFY', text)
        self.assertIn(' '.join(verify), text)
        self.assertIn('merge_verify_cmd: git status', text)

    def test_parallel_verify_success_failure_and_post_check(self):
        repo = self._git_repo()
        FakeAdapter.script = str(self._parallel_script(self.root / 'events'))
        ok_verify = [sys.executable, '-c',
                     "import os; from pathlib import Path; "
                     "assert Path('step-s1.txt').exists(); "
                     "assert os.environ['LITEORCHE_STEP_ID'] == 's1'; print('verified s1')"]
        fail_verify = [sys.executable, '-c', "import sys; print('bad s2'); sys.exit(3)"]
        scope_verify = [sys.executable, '-c',
                        "from pathlib import Path; Path('b.txt').write_text('outside')"]
        plan = self._plan([
            self._pstep('s1', verify_cmd=ok_verify),
            self._pstep('s2', verify_cmd=fail_verify),
            self._pstep('s3', verify_cmd=[sys.executable, '-c', "print('ok s3')"]),
            self._pstep('s4', verify_cmd=scope_verify),
        ], repo, 'verify_run.json')
        run = orch.ParallelRun(plan, self.root / 'verify_state.json', 'rverify')
        code, out, _ = self._capture(run.execute, out=self._out)
        self.assertEqual(code, 1)
        rows = run.state['steps']
        self.assertEqual(rows['s1']['status'], 'DONE')
        self.assertEqual(rows['s1']['verify_rc'], 0)
        self.assertIn('verified s1', rows['s1']['verify_output'])
        self.assertEqual(rows['s2']['status'], 'FAILED')
        self.assertEqual(rows['s2']['verify_rc'], 3)
        self.assertIn('bad s2', rows['s2']['verify_output'])
        self.assertIn('verify_cmd failed', rows['s2']['error'])
        self.assertEqual(rows['s3']['status'], 'DONE')
        self.assertEqual(rows['s3']['verify_rc'], 0)
        self.assertEqual(rows['s4']['status'], 'FAILED')
        self.assertEqual(rows['s4']['verify_rc'], 0)
        self.assertIn('b.txt', rows['s4']['error'])
        with self.assertRaisesRegex(wt.WorktreeError, 'DONE'):
            wt.merge_worktrees(repo, run.state, approve=True)
        merged = wt.merge_worktrees(repo, run.state, approve=True, step_ids=['s1'])
        self.assertEqual(merged['merged_steps'], ['s1'])

    def test_parallel_verify_timeout_env_and_secret_redaction(self):
        repo = self._git_repo()
        FakeAdapter.script = str(self._parallel_script(self.root / 'events'))
        secret = 'parallel-verify-secret-token'
        env_verify = [sys.executable, '-c',
                      "import os; print('TOKEN=' + os.environ.get('API_TOKEN', '')); "
                      "print('DIR=' + os.environ.get('LITEORCHE_WORKTREE_DIR', ''))"]
        plan = self._plan([
            self._pstep('s1', verify_cmd=env_verify, env={'API_TOKEN': secret}),
            self._pstep('s2', verify_cmd=[sys.executable, '-c', 'import time; time.sleep(10)'],
                        timeout=1),
        ], repo, 'verify_env.json')
        state = self.root / 'verify_env_state.json'
        run = orch.ParallelRun(plan, state, 'rvenv', process_env={'OUTER_FLAG': '1'})
        run.scrub = lambda text, mask_trailing=False, reason=False: text.replace(
            secret, '[REDACTED]')
        started = time.monotonic()
        code, _, _ = self._capture(run.execute, out=self._out)
        self.assertEqual(code, 124)
        self.assertLess(time.monotonic() - started, 8)
        rows = run.state['steps']
        self.assertEqual(rows['s1']['status'], 'DONE')
        self.assertIn('TOKEN=[REDACTED]', rows['s1']['verify_output'])
        self.assertIn('DIR=', rows['s1']['verify_output'])
        self.assertIn(str(Path(rows['s1']['worktree_path'])), rows['s1']['verify_output'])
        self.assertNotIn(secret, state.read_text(encoding='utf-8'))
        self.assertEqual(rows['s2']['status'], 'FAILED')
        self.assertEqual(rows['s2']['verify_rc'], 124)
        self.assertIn('timeout', rows['s2']['error'])

    def test_parallel_verify_persisted_and_resume_skips_worker_and_verify(self):
        repo = self._git_repo()
        worker_log = self.root / 'events'
        FakeAdapter.script = str(self._parallel_script(worker_log))
        verify_log = self.root / 'verify.log'
        verify_script = (
            "import sys; from pathlib import Path; "
            "Path(%r).open('a').write(sys.argv[1] + '\\n'); "
            "sys.exit(0 if sys.argv[1] == 's1' else 3)" % str(verify_log))
        plan = self._plan([
            self._pstep('s1', verify_cmd=[sys.executable, '-c', verify_script, 's1']),
            self._pstep('s2', verify_cmd=[sys.executable, '-c', verify_script, 's2']),
        ], repo, 'verify_resume.json')
        state = self.root / 'verify_resume_state.json'
        run = orch.ParallelRun(plan, state, 'rvres')
        code, _, _ = self._capture(run.execute, out=self._out)
        self.assertEqual(code, 1)
        self.assertEqual(run.state['steps']['s1']['status'], 'DONE')
        self.assertEqual(run.state['steps']['s2']['status'], 'FAILED')
        self.assertEqual(run.state['steps']['s2']['verify_rc'], 3)
        saved_output = run.state['steps']['s2']['verify_output']
        self.assertEqual(sorted(verify_log.read_text().splitlines()), ['s1', 's2'])
        starts = [line for line in worker_log.read_text().splitlines()
                  if line.startswith('start ')]
        self.assertEqual(sorted(starts), ['start s1', 'start s2'])

        resumed = orch.ParallelRun(plan, state)
        self.assertEqual(self._capture(resumed.execute, out=self._out)[0], 1)
        self.assertEqual(resumed.state['steps']['s2']['verify_output'], saved_output)
        self.assertEqual(sorted(verify_log.read_text().splitlines()), ['s1', 's2'])
        starts = [line for line in worker_log.read_text().splitlines()
                  if line.startswith('start ')]
        self.assertEqual(sorted(starts), ['start s1', 'start s2'])

        # Simulate an interruption after verification but before DONE was saved.
        resumed.state['steps']['s1']['status'] = 'RUNNING'
        resumed.save()
        again = orch.ParallelRun(plan, state)
        self.assertEqual(self._capture(again.execute, out=self._out)[0], 1)
        self.assertEqual(again.state['steps']['s1']['status'], 'DONE')
        self.assertEqual(sorted(verify_log.read_text().splitlines()), ['s1', 's2'])
        starts = [line for line in worker_log.read_text().splitlines()
                  if line.startswith('start ')]
        self.assertEqual(sorted(starts), ['start s1', 'start s2'])

    def test_parallel_verify_resume_rejects_changed_worktree_content(self):
        repo = self._git_repo()
        FakeAdapter.script = str(self._parallel_script(self.root / 'events_fp'))
        plan = self._plan([
            self._pstep('s1', verify_cmd=[sys.executable, '-c', 'pass']),
        ], repo, 'verify_fp.json')
        state = self.root / 'verify_fp_state.json'
        run = orch.ParallelRun(plan, state, 'rvfp')
        self.assertEqual(self._capture(run.execute, out=self._out)[0], 0)
        row = run.state['steps']['s1']
        self.assertEqual(row['status'], 'DONE')
        self.assertTrue(row.get('verify_sha256'))
        worktree = Path(row['worktree_path'])
        (worktree / 'step-s1.txt').write_text('changed after verify\n', encoding='utf-8')

        resumed = orch.ParallelRun(plan, state)
        self.assertEqual(self._capture(resumed.execute, out=self._out)[0], 1)
        row = resumed.state['steps']['s1']
        self.assertEqual(row['status'], 'FAILED')
        self.assertIn('changed after verification', row['error'])
        self.assertNotIn('s1', resumed.state['prediction'].get('worktrees', {}))
        with self.assertRaises(wt.WorktreeError):
            wt.merge_worktrees(repo, resumed.state, approve=True)
        self.assertEqual((repo / 'step-s1.txt').exists(), False)

    @unittest.skipIf(os.name == 'nt', 'Windows files have no executable bit to change')
    def test_parallel_verify_resume_rejects_mode_change(self):
        repo = self._git_repo()
        FakeAdapter.script = str(self._parallel_script(self.root / 'events_mode'))
        plan = self._plan([
            self._pstep('s1', verify_cmd=[sys.executable, '-c', 'pass']),
        ], repo, 'verify_mode.json')
        state = self.root / 'verify_mode_state.json'
        run = orch.ParallelRun(plan, state, 'rvmode')
        self.assertEqual(self._capture(run.execute, out=self._out)[0], 0)
        row = run.state['steps']['s1']
        self.assertEqual(row['status'], 'DONE')
        worktree = Path(row['worktree_path'])
        script = worktree / 'step-s1.txt'
        script.chmod(script.stat().st_mode | 0o111)
        resumed = orch.ParallelRun(plan, state)
        self.assertEqual(self._capture(resumed.execute, out=self._out)[0], 1)
        row = resumed.state['steps']['s1']
        self.assertEqual(row['status'], 'FAILED')
        self.assertIn('changed after verification', row['error'])
        self.assertNotIn('s1', resumed.state['prediction'].get('worktrees', {}))

    def test_parallel_verify_runs_for_done_state_without_verify_record(self):
        repo = self._git_repo()
        FakeAdapter.script = str(self._parallel_script(self.root / 'events_norecord'))
        verify_log = self.root / 'verify_norecord.log'
        verify = [sys.executable, '-c',
                  "from pathlib import Path; Path(%r).open('a').write('run\\n')"
                  % str(verify_log)]
        plan = self._plan([self._pstep('s1', verify_cmd=verify)],
                          repo, 'verify_norecord.json')
        state = self.root / 'verify_norecord_state.json'
        run = orch.ParallelRun(plan, state, 'rvnr')
        self.assertEqual(self._capture(run.execute, out=self._out)[0], 0)
        self.assertEqual(verify_log.read_text(encoding='utf-8').splitlines(), ['run'])
        saved = json.loads(state.read_text(encoding='utf-8'))
        row = saved['steps']['s1']
        row.update(status='DONE', verify_rc=None, verify_started=False,
                   verify_output='')
        row.pop('verify_sha256', None)
        state.write_text(json.dumps(saved), encoding='utf-8')
        resumed = orch.ParallelRun(plan, state)
        self.assertEqual(self._capture(resumed.execute, out=self._out)[0], 0)
        row = resumed.state['steps']['s1']
        self.assertEqual(row['status'], 'DONE')
        self.assertEqual(row['verify_rc'], 0)
        self.assertTrue(row.get('verify_sha256'))
        self.assertEqual(verify_log.read_text(encoding='utf-8').splitlines(),
                         ['run', 'run'])

    def test_parallel_verify_does_not_block_other_worker_timeout(self):
        repo = self._git_repo()
        log = self.root / 'events_nb'
        script = self._parallel_script(log, sleep=1.2)
        script.write_text(script.read_text().replace(
            'time.sleep(SLEEP)',
            "time.sleep(0 if tag == 'a' else SLEEP)"), encoding='utf-8')
        FakeAdapter.script = str(script)
        plan = self._plan([
            self._pstep('a', verify_cmd=[sys.executable, '-c',
                                         'import time; time.sleep(1.8)'], timeout=10),
            self._pstep('b', timeout=1),
        ], repo, max_parallel=2)
        run = orch.ParallelRun(plan, self.root / 'nb_state.json', 'rnb')
        started = time.monotonic()
        code, _, _ = self._capture(run.execute, out=self._out)
        # Windows starts the many git and Python child processes much more slowly.
        self.assertLess(time.monotonic() - started, 12.0 if os.name == 'nt' else 4.0)
        self.assertEqual(code, 124)
        rows = run.state['steps']
        self.assertEqual(rows['a']['status'], 'DONE')
        self.assertEqual(rows['b']['status'], 'FAILED')
        self.assertEqual(rows['b']['error'], 'Timeout')

    def test_parallel_verify_interrupt_stops_process_group(self):
        repo = self._git_repo()
        FakeAdapter.script = str(self._parallel_script(self.root / 'events_int'))
        child = ("from pathlib import Path; import time; Path('started').touch(); "
                 "time.sleep(1.0); Path('survived').touch()")
        verify = [sys.executable, '-c',
                  'import subprocess,sys,time; '
                  'subprocess.Popen([sys.executable, "-c", %r]); time.sleep(10)' % child]
        plan = self._plan([self._pstep('s1', verify_cmd=verify, timeout=10)],
                          repo, 'interrupt_verify.json')
        state = self.root / 'interrupt_verify_state.json'
        run = orch.ParallelRun(plan, state, 'rint')
        real_sleep = time.sleep

        real_communicate = subprocess.Popen.communicate

        def interrupting_communicate(proc, *args, **kwargs):
            if any('subprocess.Popen' in str(item) for item in (proc.args or [])):
                deadline = time.monotonic() + 5
                while time.monotonic() < deadline:
                    try:
                        saved = json.loads(state.read_text(encoding='utf-8'))
                    except (OSError, ValueError):
                        saved = {}
                    row = saved.get('steps', {}).get('s1', {})
                    if (row.get('verify_started') and row.get('worktree_path') and
                            (Path(row['worktree_path']) / 'started').exists()):
                        raise KeyboardInterrupt
                    real_sleep(.02)
            return real_communicate(proc, *args, **kwargs)

        with patch.object(subprocess.Popen, 'communicate', interrupting_communicate):
            with self.assertRaises(KeyboardInterrupt):
                run.execute(out=self._out)
        saved = json.loads(state.read_text(encoding='utf-8'))
        self.assertTrue(saved['steps']['s1']['verify_started'])
        self.assertEqual(saved['steps']['s1']['status'], 'VERIFYING')
        self.assertIsNone(saved['steps']['s1']['verify_rc'])
        directory = Path(saved['steps']['s1']['worktree_path'])
        deadline = time.monotonic() + 3
        while time.monotonic() < deadline and not (directory / 'started').exists():
            real_sleep(.02)
        self.assertTrue((directory / 'started').exists())
        real_sleep(1.2)
        self.assertFalse((directory / 'survived').exists())

    def test_parallel_verify_saves_before_start_and_resume_refuses_rerun(self):
        repo = self._git_repo()
        FakeAdapter.script = str(self._parallel_script(self.root / 'events_pre'))
        verify_log = self.root / 'verify_pre.log'
        verify = [sys.executable, '-c',
                  "import sys, time; from pathlib import Path; "
                  "Path(%r).open('a').write('run\\n'); time.sleep(.5)" % str(verify_log)]
        plan = self._plan([self._pstep('s1', verify_cmd=verify)], repo, 'pre_verify.json')
        state = self.root / 'pre_verify_state.json'
        run = orch.ParallelRun(plan, state, 'rpre')
        result = {}

        def target():
            result['code'] = run.execute()

        thread = threading.Thread(target=target, daemon=True)
        thread.start()
        deadline = time.monotonic() + 3
        saved = None
        while time.monotonic() < deadline:
            try:
                saved = json.loads(state.read_text(encoding='utf-8'))
            except (OSError, ValueError):
                saved = None
            if saved and saved['steps']['s1'].get('verify_started'):
                break
            time.sleep(.02)
        self.assertIsNotNone(saved)
        self.assertTrue(saved['steps']['s1']['verify_started'])
        self.assertEqual(saved['steps']['s1']['status'], 'VERIFYING')
        self.assertIsNone(saved['steps']['s1']['verify_rc'])
        snapshot = self.root / 'pre_verify_interrupted.json'
        snapshot.write_text(json.dumps(saved), encoding='utf-8')
        thread.join(timeout=3)
        self.assertFalse(thread.is_alive())
        resumed = orch.ParallelRun(plan, snapshot, 'rpre')
        code, _, _ = self._capture(resumed.execute, out=self._out)
        self.assertEqual(code, 1)
        row = resumed.state['steps']['s1']
        self.assertEqual(row['status'], 'FAILED')
        self.assertIn('interrupted', row['error'])
        self.assertEqual(verify_log.read_text(encoding='utf-8').splitlines(), ['run'])

    def test_parallel_verify_failure_and_timeout_recheck_files(self):
        repo = self._git_repo()
        FakeAdapter.script = str(self._parallel_script(self.root / 'events_recheck'))
        fail_verify = [sys.executable, '-c',
                       "from pathlib import Path; Path('extra-s1.txt').write_text('x'); "
                       "import sys; sys.exit(3)"]
        timeout_verify = [sys.executable, '-c',
                          "from pathlib import Path; import time; "
                          "Path('extra-s2.txt').write_text('y'); time.sleep(10)"]
        plan = self._plan([
            self._pstep('s1', allow=['step-s1.txt', 'extra-s1.txt'],
                        verify_cmd=fail_verify),
            self._pstep('s2', allow=['step-s2.txt', 'extra-s2.txt'],
                        verify_cmd=timeout_verify, timeout=1),
        ], repo, 'recheck_plan.json', max_parallel=2)
        state = self.root / 'recheck_state.json'
        with self.assertRaises(api.LiteOrcheError) as ctx:
            api.run_parallel(plan, state, 'rrecheck', out=self._out)
        result = ctx.exception.result
        self.assertEqual((ctx.exception.code, ctx.exception.exit_code), ('timeout', 124))
        self.assertEqual(result['status'], 'timeout')
        steps = {s['step_id']: s for s in result['steps']}
        self.assertIn('extra-s1.txt', steps['s1']['changed_files'])
        self.assertIn('extra-s2.txt', steps['s2']['changed_files'])
        self.assertEqual(steps['s1']['status'], 'FAILED')
        self.assertEqual(steps['s2']['status'], 'FAILED')

    def test_parallel_post_verify_git_error_fails_only_that_step(self):
        repo = self._git_repo()
        FakeAdapter.script = str(self._parallel_script(self.root / 'events_git'))
        verify = [sys.executable, '-c', 'pass']
        plan = self._plan([
            self._pstep('s1', verify_cmd=verify),
            self._pstep('s2', verify_cmd=verify),
        ], repo, 'post_git_plan.json', max_parallel=2)
        run = orch.ParallelRun(plan, self.root / 'post_git_state.json', 'rpgit')
        real = orch.check_files
        calls = {}

        def flaky(snapshot, allow, no_commit, require_change, cwd=None):
            calls[cwd] = calls.get(cwd, 0) + 1
            if Path(str(cwd)).name == 's1' and calls[cwd] == 2:
                raise orch.GitError('post verify git boom')
            return real(snapshot, allow, no_commit, require_change, cwd=cwd)

        with patch.object(orch, 'check_files', side_effect=flaky):
            code, _, _ = self._capture(run.execute, out=self._out)
        self.assertEqual(code, 1)
        rows = run.state['steps']
        self.assertEqual(rows['s1']['status'], 'FAILED')
        self.assertIn('post verify git boom', rows['s1']['error'])
        self.assertEqual(rows['s2']['status'], 'DONE')

    def test_cli_parallel_verify_state_never_stores_secret_output(self):
        repo = self._git_repo()
        FakeAdapter.script = str(self._parallel_script(self.root / 'events_secret'))
        secret = 'cli-parallel-verify-secret-1234'
        plan = self._plan([
            self._pstep('s1', env={'API_TOKEN': secret},
                        verify_cmd=[sys.executable, '-c',
                                    "import os; print('OK=' + os.environ['API_TOKEN'])"]),
            self._pstep('s2', env={'API_TOKEN': secret},
                        verify_cmd=[sys.executable, '-c',
                                    "import os, sys; print('BAD=' + os.environ['API_TOKEN']); "
                                    "sys.exit(3)"]),
        ], repo, 'cli_secret_verify.json', max_parallel=2)
        state = self.root / 'cli_secret_verify_state.json'
        code, out, err = self._capture(
            cli.main, ['run-parallel', '--plan', str(plan), '--state', str(state),
                       '--run-id', 'rcli_sec'])
        self.assertEqual(code, 1, out + err)
        saved_text = state.read_text(encoding='utf-8')
        self.assertNotIn(secret, saved_text)
        saved = json.loads(saved_text)
        rows = saved['steps']
        self.assertEqual(rows['s1']['status'], 'DONE')
        self.assertIn('[REDACTED]', rows['s1']['verify_output'])
        self.assertEqual(rows['s2']['status'], 'FAILED')
        self.assertIn('[REDACTED]', rows['s2']['verify_output'])
        self.assertIn('[REDACTED]', rows['s2']['error'])
        self.assertNotIn(secret, rows['s2']['error'])

    def test_parallel_verify_timeout_json_api_status_and_other_steps_continue(self):
        repo = self._git_repo()
        FakeAdapter.script = str(self._parallel_script(self.root / 'events_vto'))
        plan = self._plan([
            self._pstep('s1', verify_cmd=[sys.executable, '-c', 'pass']),
            self._pstep('s2', verify_cmd=[sys.executable, '-c',
                                          'import time; time.sleep(10)'], timeout=1),
        ], repo, 'vtimeout.json', max_parallel=2)
        state = self.root / 'vtimeout_state.json'
        code, out, err = self._capture(
            cli.main, ['run-parallel', '--plan', str(plan), '--state', str(state),
                       '--run-id', 'rvto', '--json'])
        self.assertEqual(code, 124, out + err)
        envelope = json.loads(out)
        self.assertEqual((envelope['error']['code'], envelope['result']['status']),
                         ('timeout', 'timeout'))
        steps = {s['step_id']: s for s in envelope['result']['steps']}
        self.assertEqual(steps['s1']['status'], 'DONE')
        self.assertEqual(steps['s2']['status'], 'FAILED')
        self.assertEqual(steps['s2']['verify_rc'], 124)

    def test_resume_completed_worker_past_timeout_is_not_failed(self):
        repo = self._git_repo()
        plan = self._plan([self._pstep(
            'a', timeout=1, verify_cmd=[sys.executable, '-c', 'pass'])], repo, 'late_done.json')
        path = self.root / 'late_done_state.json'
        run = orch.ParallelRun(plan, path, 'rlate')
        info = wt.create_worktree(repo, run.run_id, 'a', run.base_sha,
                                  worktree_root=run.worktree_root, branch_prefix=run.branch_prefix)
        run.state['worktrees'].append(info)
        run.state['steps']['a'].update(
            worktree_path=str(info['path']), worker_id='worker',
            status='RUNNING', started_at_epoch=0)
        run.save()
        (Path(info['path']) / 'step-a.txt').write_text('done', encoding='utf-8')
        store = rt.WorkerStore(None, run.run_id, 'worker')
        store.write_state(dict(status=rt.COMPLETED, attempt_id='late', returncode=0))
        reply = ('ID: a\nStatus: done\nVerification: pass\nChanged: step-a.txt\n'
                 'Checks: ok\nNotes: none')
        with patch.object(orch, 'extract_reply', return_value=reply), \
             patch.object(orch, 'cancel_worker') as cancel:
            code, _, _ = self._capture(run.execute, out=self._out)
        cancel.assert_not_called()
        self.assertEqual(code, 0)
        row = run.state['steps']['a']
        self.assertEqual(row['status'], 'DONE')
        self.assertEqual(row['verify_rc'], 0)

    def test_parallel_verify_redacts_os_environ_secret_before_state_save(self):
        repo = self._git_repo()
        FakeAdapter.script = str(self._parallel_script(self.root / 'events_envsec'))
        secret = 'env-verify-secret-token-9876'
        verify = [sys.executable, '-c',
                  "import os; print('ENV=' + os.environ['CI_API_TOKEN'])"]
        plan = self._plan([self._pstep('s1', verify_cmd=verify)], repo, 'envsec.json')
        state = self.root / 'envsec_state.json'
        with patch.dict(os.environ, {'CI_API_TOKEN': secret}):
            run = orch.ParallelRun(plan, state, 'renvsec')
            code, _, _ = self._capture(run.execute, out=self._out)
        self.assertEqual(code, 0)
        saved_text = state.read_text(encoding='utf-8')
        self.assertNotIn(secret, saved_text)
        row = json.loads(saved_text)['steps']['s1']
        self.assertEqual(row['status'], 'DONE')
        self.assertIn('[REDACTED]', row['verify_output'])

    def test_parallel_first_git_check_error_fails_only_that_step(self):
        repo = self._git_repo()
        FakeAdapter.script = str(self._parallel_script(self.root / 'events_firstgit'))
        plan = self._plan([self._pstep('s1'), self._pstep('s2')], repo,
                          'first_git.json', max_parallel=2)
        run = orch.ParallelRun(plan, self.root / 'first_git_state.json', 'rfg1')
        real = orch.check_files
        calls = {}

        def flaky(snapshot, allow, no_commit, require_change, cwd=None):
            calls[cwd] = calls.get(cwd, 0) + 1
            if Path(str(cwd)).name == 's1' and calls[cwd] == 1:
                raise orch.GitError('first check git boom')
            return real(snapshot, allow, no_commit, require_change, cwd=cwd)

        with patch.object(orch, 'check_files', side_effect=flaky):
            code, _, _ = self._capture(run.execute, out=self._out)
        self.assertEqual(code, 1)
        rows = run.state['steps']
        self.assertEqual(rows['s1']['status'], 'FAILED')
        self.assertIn('first check git boom', rows['s1']['error'])
        self.assertEqual(rows['s2']['status'], 'DONE')
        self.assertIn('s2', run.state['prediction']['worktrees'])
        merged = wt.merge_worktrees(repo, run.state, approve=True, step_ids=['s2'])
        self.assertEqual(merged['merged_steps'], ['s2'])

    def test_parallel_prediction_excludes_broken_git_worktree(self):
        repo = self._git_repo()
        base = self._head(repo)
        plan = self._plan([self._pstep('s1'), self._pstep('s2')], repo, 'broken_git.json')
        run = orch.ParallelRun(plan, self.root / 'broken_git_state.json', 'rbrk')
        infos = []
        for sid in ('s1', 's2'):
            info = wt.create_worktree(
                repo, run.run_id, sid, base,
                worktree_root=run.worktree_root, branch_prefix=run.branch_prefix)
            (Path(info['path']) / ('step-%s.txt' % sid)).write_text(sid + '\n', encoding='utf-8')
            infos.append(info)
        run.state['worktrees'] = infos
        for sid in ('s1', 's2'):
            run.state['steps'][sid]['status'] = 'DONE'
        dot_git = Path(infos[0]['path']) / '.git'
        # Git for Windows can mark it read-only or hidden: clear the former to unlink,
        # and recreate it because a hidden file cannot be overwritten.
        dot_git.chmod(dot_git.stat().st_mode | stat.S_IWRITE)
        dot_git.unlink()
        dot_git.write_text('gitdir: /nonexistent\n', encoding='utf-8')
        code, _, _ = self._capture(run.execute, out=self._out)
        self.assertEqual(code, 1)
        rows = run.state['steps']
        self.assertEqual(rows['s1']['status'], 'FAILED')
        self.assertIn('git', rows['s1']['error'].lower())
        self.assertEqual(rows['s2']['status'], 'DONE')
        self.assertEqual(sorted(run.state['prediction']['worktrees']), ['s2'])
        merged = wt.merge_worktrees(repo, run.state, approve=True, step_ids=['s2'])
        self.assertEqual(merged['merged_steps'], ['s2'])
        self.assertEqual((repo / 'step-s2.txt').read_text(encoding='utf-8'), 's2\n')

    def test_parallel_verify_timeout_stops_process_group(self):
        repo = self._git_repo()
        FakeAdapter.script = str(self._parallel_script(self.root / 'events_tchild'))
        child = ("from pathlib import Path; import time; "
                 "time.sleep(1.5); Path('survived').touch()")
        verify = [sys.executable, '-c',
                  'import subprocess,sys,time; '
                  'subprocess.Popen([sys.executable, "-c", %r]); time.sleep(10)' % child]
        plan = self._plan([self._pstep('s1', verify_cmd=verify, timeout=1)],
                          repo, 'timeout_child.json')
        run = orch.ParallelRun(plan, self.root / 'timeout_child_state.json', 'rtchild')
        started = time.monotonic()
        code, _, _ = self._capture(run.execute, out=self._out)
        self.assertEqual(code, 124)
        self.assertLess(time.monotonic() - started, 5)
        row = run.state['steps']['s1']
        self.assertEqual(row['status'], 'FAILED')
        self.assertEqual(row['verify_rc'], 124)
        time.sleep(1.8)
        self.assertFalse((Path(row['worktree_path']) / 'survived').exists())

    def test_parallel_requires_explicit_allow(self):
        repo = self._git_repo()
        for missing in (True, False):
            step = self._pstep('s1', allow=None)
            if missing:
                del step['allow']
            plan = self._plan([step], repo)
            code, _, err = self._capture(cli.main, ['run-parallel', '--plan', str(plan),
                                                    '--state', str(self.root / 'state'), '--dry-run'])
            self.assertEqual(code, 2)
            self.assertIn('allow is required', err)

    def test_outside_allow_fails_and_blocks_merge(self):
        repo = self._git_repo()
        FakeAdapter.script = str(self._parallel_script(self.root / 'events'))
        setup = [sys.executable, '-c', "from pathlib import Path; Path('a.txt').write_text('bad')"]
        plan = self._plan([self._pstep('s1', allow=[], setup_cmd=setup)], repo)
        run = orch.ParallelRun(plan, self.root / 'state', 'scope')
        code, out, _ = self._capture(run.execute, out=self._out)
        self.assertEqual(code, 1)
        self.assertIn('Preview cleanup: clean --state', out)
        self.assertIn('--step s1', out)
        row = run.state['steps']['s1']
        self.assertEqual(row['status'], 'FAILED')
        self.assertIn('a.txt', row['error'])
        self.assertIn('step-s1.txt', row['error'])
        with self.assertRaisesRegex(wt.WorktreeError, 'DONE'):
            wt.merge_worktrees(repo, run.state, approve=True)

    def test_parallel_run_rejects_depends_on(self):
        repo = self._git_repo()
        plan = self._plan([self._pstep('s1', depends_on=['s0'])], repo)
        state = self.root / 'state.json'
        with self.assertRaises(orch.RunError) as ctx:
            orch.ParallelRun(plan, state, 'r1')
        self.assertEqual(ctx.exception.code, 2)
        self.assertIn('depends_on', str(ctx.exception))
        code, out, err = self._capture(
            cli.main, ['run-parallel', '--plan', str(plan), '--state', str(state)])
        self.assertEqual(code, 2)
        self.assertIn('depends_on', err)
        self.assertFalse(state.exists())

    def test_parallel_run_dry_run_makes_no_changes(self):
        repo = self._git_repo()
        base = self._head(repo)
        plan = self._plan([self._pstep('s1'), self._pstep('s2')], repo)
        state = self.root / 'dry_state.json'
        code, out, err = self._capture(
            cli.main, ['run-parallel', '--plan', str(plan), '--state', str(state),
                       '--run-id', 'rdry', '--dry-run'])
        self.assertEqual(code, 0, out + err)
        self.assertIn('STEP | PROFILE | BRANCH | SETUP', out)
        self.assertIn('liteorche/rdry/s1', out)
        self.assertFalse(state.exists())
        self.assertEqual(self._head(repo), base)
        self.assertEqual(self._git(repo, 'status', '--porcelain').stdout, '')
        listed = [line for line in self._git(repo, 'worktree', 'list', '--porcelain').stdout.splitlines()
                  if line.startswith('worktree ')]
        self.assertEqual(len(listed), 1)
        wt_dir = rt.runtime_root() / 'worktrees'
        if wt_dir.exists():
            self.assertEqual([p for p in wt_dir.rglob('*') if p.is_file()], [])

    def test_parallel_run_executes_and_saves_state(self):
        repo = self._git_repo()
        base = self._head(repo)
        log = self.root / 'events.log'
        FakeAdapter.script = str(self._parallel_script(log, sleep=0.3))
        plan = self._plan(
            [self._pstep('s1'), self._pstep('s2'), self._pstep('s3')], repo,
            worktree_root=str(self.root / 'wts'))
        state = self.root / 'state.json'
        code, out, err = self._capture(
            cli.main, ['run-parallel', '--plan', str(plan), '--state', str(state),
                       '--run-id', 'rpar', '--max-parallel', '2', '--timeout', '60'])
        self.assertEqual(code, 0, out + err)
        self.launcher.wait_idle()
        self.assertIn('PARALLEL RUN: rpar', out)
        self.assertIn('PREDICTION: clean', out)

        data = json.loads(state.read_text(encoding='utf-8'))
        self.assertEqual(data['run_id'], 'rpar')
        self.assertEqual(data['base_sha'], base)
        self.assertEqual(data['max_parallel'], 2)
        self.assertEqual(sorted(w['step_id'] for w in data['worktrees']),
                         ['s1', 's2', 's3'])
        for info in data['worktrees']:
            sid = info['step_id']
            self.assertEqual(info['base_sha'], base)
            self.assertEqual(info['branch'], 'liteorche/rpar/' + sid)
            self.assertTrue(Path(info['path']).is_dir())
            self.assertTrue((Path(info['path']) / ('step-%s.txt' % sid)).is_file())
        for sid in ('s1', 's2', 's3'):
            self.assertEqual(data['steps'][sid]['status'], 'DONE', data['steps'][sid])
        prediction = data['prediction']
        self.assertIsInstance(prediction, dict)
        self.assertFalse(prediction.get('has_conflicts'))
        self.assertEqual(prediction.get('base_sha'), base)
        if wt.supports_merge_tree_write_tree(repo):
            self.assertEqual(prediction.get('method'), 'merge-tree')
            self.assertRegex(prediction.get('predicted_tree_sha') or '',
                             r'^[0-9a-f]{40,64}$')
        else:
            self.assertEqual(prediction.get('method'), 'fallback_overlap')

        self.assertEqual(self._head(repo), base)
        self.assertEqual(self._git(repo, 'status', '--porcelain').stdout, '')

        events = [tuple(line.split()) for line in log.read_text(encoding='utf-8').splitlines()
                  if line.strip()]
        active = set()
        peak = 0
        started = set()
        ended = set()
        for kind, tag in events:
            if kind == 'start':
                active.add(tag)
                started.add(tag)
            elif kind == 'end':
                active.discard(tag)
                ended.add(tag)
            peak = max(peak, len(active))
        self.assertEqual(started, {'s1', 's2', 's3'})
        self.assertEqual(ended, {'s1', 's2', 's3'})
        self.assertGreaterEqual(peak, 1)
        self.assertLessEqual(peak, 2)

    def test_parallel_run_enforces_max_parallel_one(self):
        repo = self._git_repo()
        log = self.root / 'events_one.log'
        FakeAdapter.script = str(self._parallel_script(log, sleep=0.15))
        plan = self._plan([self._pstep('s1'), self._pstep('s2')], repo,
                          worktree_root=str(self.root / 'wts1'))
        state = self.root / 'state_one.json'
        code, out, err = self._capture(
            cli.main, ['run-parallel', '--plan', str(plan), '--state', str(state),
                       '--run-id', 'rone', '--max-parallel', '1', '--timeout', '60'])
        self.assertEqual(code, 0, out + err)
        self.launcher.wait_idle()
        events = [tuple(line.split()) for line in log.read_text(encoding='utf-8').splitlines()
                  if line.strip()]
        self.assertEqual(events, [('start', 's1'), ('end', 's1'),
                                  ('start', 's2'), ('end', 's2')])


class CliMergeCleanTests(WorktreeTestBase):
    def test_merge_preview_ignores_only_unrelated_root_workflow(self):
        repo = self._git_repo()
        state = self._predicted(repo, self._head(repo), {'s1': {'a.txt': 'one'},
                                                       's2': {'WorkFlow/new.md': 'two'}})
        folder = repo / 'workflow'
        folder.mkdir()
        (folder / 'old.md').touch()
        path = self.root / 'state'
        path.write_text(json.dumps(state))
        args = ['merge', '--state', str(path), '--step', 's1']
        self.assertEqual(self._capture(cli.main, args)[0], 0)
        (folder / 'old.md').unlink()
        (folder / 'new.md').touch()
        code, _, err = self._capture(cli.main, args + ['--approve'])
        self.assertEqual(code, 0, err)
        self.assertEqual((repo / 'a.txt').read_text(), 'one')
        self.assertTrue((folder / 'new.md').exists())
        args[-1] = 's2'
        self.assertEqual(self._capture(cli.main, args)[0], 0)
        code, _, err = self._capture(cli.main, args + ['--approve'])
        self.assertEqual(code, 2, err)
        self.assertIn('dirty', err)

    def test_workflow_exemption_keeps_other_dirty_checks(self):
        repo = self._git_repo()
        state = self._predicted(repo, self._head(repo), {'s1': {'a.txt': 'one'}})
        (repo / 'workflow').mkdir()
        (repo / 'workflow/notes.md').touch()
        for name in ('workflow-other.md', 'nested/workflow/notes.md', 'other.txt'):
            target = repo / name
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text('dirty')
            with self.assertRaisesRegex(wt.WorktreeError, 'dirty'):
                wt.merge_worktrees(repo, state, approve=True, home=self.home)
            target.unlink()
        self._git(repo, 'add', 'other.txt')
        with self.assertRaises(wt.WorktreeError):
            wt.merge_worktrees(repo, state, approve=True, home=self.home)

    def test_approval_requires_current_preview(self):
        repo = self._git_repo()
        state = self._predicted(repo, self._head(repo), {'s1': {'a.txt': 'one'}})
        path = self.root / 'state'
        path.write_text(json.dumps(state))
        target = Path(state['worktrees'][0]['path']) / 'a.txt'
        for command in ('merge', 'clean'):
            args = [command, '--state', str(path)]
            def refused():
                code, _, err = self._capture(cli.main, args + ['--approve'])
                self.assertEqual(code, 2, err)
                self.assertIn('NEXT:', err)
                self.assertTrue(target.exists())
            refused()
            self.assertEqual(self._capture(cli.main, args)[0], 0)
            if command == 'merge':
                target.write_text('new content')
                refused()
                target.write_text('one')
            else:
                args.append('--force')
                refused()
            self.assertEqual(self._capture(cli.main, args)[0], 0)
            code, _, err = self._capture(cli.main, args + ['--approve'])
            self.assertEqual(code, 0, err)


    def test_combined_verification_failure_keeps_both_steps_without_commit_or_reapply(self):
        repo = self._git_repo()
        base = self._head(repo)
        FakeAdapter.script = str(self._parallel_script(self.root / 'events'))
        verify = [sys.executable, '-c',
                  "from pathlib import Path; import sys; "
                  "sys.exit(7 if len(list(Path.cwd().glob('step-*.txt'))) > 1 else 0)"]
        steps = [self._pstep(sid, verify_cmd=verify) for sid in ('s1', 's2')]
        plan = self._plan(steps, repo, merge_verify_cmd=verify)
        path = self.root / 'state.json'
        api.run_parallel(plan, path, timeout=30)
        self.launcher.wait_idle()
        saved = json.loads(path.read_text(encoding='utf-8'))
        self.assertEqual([row['verify_rc'] for row in saved['steps'].values()], [0, 0])
        self.assertEqual(saved['merge_verify_cmd'], verify)
        self.assertEqual(saved['merge_verify_timeout'], 30)
        self._capture(cli.main, ['merge', '--state', str(path)])
        args = ['merge', '--state', str(path), '--approve', '--commit']
        code, out, err = self._capture(cli.main, args)
        self.assertEqual(code, 1, out + err)
        self.assertIn('merge_verify_cmd failed (rc 7)', out)
        self.assertIn('Next:', out)
        saved = json.loads(path.read_text(encoding='utf-8'))
        self.assertTrue(saved['merge_applied'])
        self.assertIs(saved['merge_verified'], False)
        self.assertEqual(saved['merge_verify_rc'], 7)
        self.assertCountEqual(saved['merged_steps'], ['s1', 's2'])
        self.assertEqual(self._git(repo, 'write-tree').stdout.strip(), saved['merge_index'])
        for sid in ('s1', 's2'):
            self.assertEqual((repo / f'step-{sid}.txt').read_text(), sid + '\n')
        code, _, err = self._capture(cli.main, args)
        self.assertNotEqual(code, 0)
        self.assertIn('No remaining steps', err)
        self.assertEqual(self._head(repo), base)

    def test_merge_verify_launch_error_shows_preview_and_private_redacted_log(self):
        repo = self._git_repo()
        state = self._predicted(repo, self._head(repo), {'s1': {'a.txt': 'one'}})
        state['merge_verify_cmd'] = ['check']
        path = self.root / 'state.json'
        path.write_text(json.dumps(state), encoding='utf-8')
        self._capture(cli.main, ['merge', '--state', str(path)])
        secret = 'fake-merge-token'
        detail = 'cannot launch check: ' + secret + '\n' + 'x' * 500 + ' end of output'
        with patch.dict(os.environ, API_TOKEN=secret), \
                patch.object(orch, 'run_process_group', side_effect=FileNotFoundError(detail)):
            code, out, err = self._capture(cli.main, ['merge', '--state', str(path), '--approve'])
        self.assertEqual(code, 1, out + err)
        self.assertIn('merge_verify_cmd failed (rc 127)', out)
        self.assertIn('cannot launch check: [REDACTED]', out)
        self.assertNotIn(secret, out + err + path.read_text(encoding='utf-8'))
        self.assertNotIn('end of output', out)
        self.assertIn('; log: ', out)
        log = Path(out.split('; log: ', 1)[1].splitlines()[0])
        self.assertEqual(log.read_text(encoding='utf-8').strip(), detail.replace(secret, '[REDACTED]'))
        if os.name != 'nt':
            self.assertEqual(log.stat().st_mode & 0o077, 0)

    def test_partial_merge_previews_then_verifies_target_before_commit(self):
        repo = self._git_repo()
        base = self._head(repo)
        state = self._predicted(repo, base, {'s1': {'a.txt': 'one'}, 's2': {'b.txt': 'two'}})
        state['merge_verify_cmd'] = 'git status --short'
        path = self.root / 'state.json'
        path.write_text(json.dumps(state), encoding='utf-8')
        args = ['merge', '--state', str(path), '--step', 's1', '--commit']
        with patch.object(orch, 'run_verify') as verify:
            code, out, err = self._capture(cli.main, args)
            self.assertEqual(code, 0, err)
            self.assertIn('merge_verify_cmd: git status --short', out)
            verify.assert_not_called()
        preview = json.loads(path.read_text(encoding='utf-8'))
        self.assertEqual(len(preview.pop('merge_preview_sha256')), 64)
        self.assertEqual(preview, state)
        run_verify = orch.run_verify

        def check(cmd, cwd, timeout, env):
            checkpoint = json.loads(path.read_text(encoding='utf-8'))
            self.assertEqual(checkpoint['merged_steps'], ['s1'])
            self.assertTrue(checkpoint['merge_applied'])
            self.assertIsNone(checkpoint['merge_verified'])
            self.assertEqual(Path(cwd), repo)
            self.assertIsNone(env)
            self.assertEqual(self._head(repo), base)
            self.assertEqual((repo / 'a.txt').read_text(), 'one')
            self.assertEqual((repo / 'b.txt').read_text(), 'base\n')
            return run_verify(cmd, cwd, timeout, env=env)

        with patch.object(orch, 'run_verify', side_effect=check) as verify:
            code, out, err = self._capture(cli.main, args + ['--approve'])
            self.assertEqual(code, 0, out + err)
            verify.assert_called_once()
        self.assertIn('verification passed', out)
        self.assertNotEqual(self._head(repo), base)
        saved = json.loads(path.read_text(encoding='utf-8'))
        self.assertTrue(saved['merge_verified'])
        self.assertEqual(saved['merge_verify_rc'], 0)

        with patch.object(orch, 'run_verify', return_value=(5, 'failed')) as verify:
            with self.assertRaisesRegex(api.LiteOrcheError, 'Next:') as ctx:
                api.merge(path, approve=True, env={'CHECK_MODE': 'combined'})
            self.assertEqual(verify.call_args.kwargs['env'], {'CHECK_MODE': 'combined'})
        self.assertEqual(ctx.exception.result['merged_steps'], ['s2'])
        self.assertEqual(ctx.exception.result['already_merged_steps'], ['s1'])
        self.assertIs(json.loads(path.read_text(encoding='utf-8'))['merge_verified'], False)

    def test_sequential_steps_and_explicit_commit(self):
        repo = self._git_repo()
        base = self._head(repo)
        state = self._predicted(repo, base, {'s1': {'a.txt': 'one'}, 's2': {'b.txt': 'two'}})
        path = self.root / 'state'
        path.write_text(json.dumps(state))
        args = ['merge', '--state', str(path)]
        self._capture(cli.main, args + ['--step', 's1'])
        code, out, err = self._capture(cli.main, args + ['--approve', '--step', 's1'])
        self.assertEqual(code, 0, err)
        self.assertEqual(self._head(repo), base)
        preview = self._capture(cli.main, args)[1]
        self.assertIn('s2: b.txt', preview)
        self.assertNotIn('s1:', preview)
        code, out, err = self._capture(cli.main, args + ['--approve', '--step', 's2', '--commit'])
        self.assertEqual(code, 0, err)
        self.assertNotEqual(self._head(repo), base)
        self.assertIn('commit: ' + self._head(repo), out)
        saved = json.loads(path.read_text())
        self.assertEqual(saved['merged_steps'], ['s1', 's2'])
        self.assertNotIn('merge_verify_cmd', saved)
        self.assertNotIn('merge_verified', saved)
        self.assertNotIn('merge_verify_cmd', out)
        self.assertEqual(self._git(repo, 'status', '--porcelain').stdout, '')
        self.assertEqual((repo / 'a.txt').read_text(), 'one')
        self.assertEqual((repo / 'b.txt').read_text(), 'two')

    def test_sequential_merge_after_manual_commit(self):
        repo = self._git_repo()
        state = self._predicted(repo, self._head(repo), {'s1': {'a.txt': 'one'}, 's2': {'b.txt': 'two'}})
        wt.merge_worktrees(repo, state, approve=True, step_ids=['s1'])
        self._git(repo, 'commit', '-q', '-m', 'First step')
        result = wt.merge_worktrees(repo, state, approve=True, step_ids=['s2'])
        self.assertEqual(result['merged_steps'], ['s2'])
        self.assertEqual(state['merge_head'], self._head(repo))
        self.assertEqual((repo / 'b.txt').read_text(), 'two')

    def test_commit_failure_keeps_applied_step_cleanable(self):
        repo = self._git_repo()
        state = self._predicted(repo, self._head(repo), {'s1': {'a.txt': 'one'}})
        path = self.root / 'state'
        path.write_text(json.dumps(state))
        args = ['--state', str(path), '--approve']
        git = wt._git

        def fail_commit(root, *cmd, **kwargs):
            if cmd[0] == 'commit':
                self.assertEqual(json.loads(path.read_text())['merged_steps'], ['s1'])
                raise wt.WorktreeError('commit rejected')
            return git(root, *cmd, **kwargs)

        self._capture(cli.main, ['merge', *args[:-1]])
        with patch.object(wt, '_git', side_effect=fail_commit):
            code, _, err = self._capture(cli.main, ['merge', *args, '--commit'])
        self.assertEqual(code, 2)
        self.assertIn('commit rejected', err)
        self.assertEqual((repo / 'a.txt').read_text(), 'one')
        self._capture(cli.main, ['clean', *args[:-1]])
        code, _, err = self._capture(cli.main, ['clean', *args])
        self.assertEqual(code, 0, err)

    def test_partial_clean_and_failure_checkpoint(self):
        repo = self._git_repo()
        state = self._predicted(repo, self._head(repo),
                                {'s1': {}, 's2': {'a.txt': 'one'}, 's3': {'b.txt': 'two'}})
        path = self.root / 'state'
        path.write_text(json.dumps(state))
        args = ['--state', str(path), '--approve']
        self._capture(cli.main, ['clean', *args[:-1], '--step', 's1'])
        code, out, err = self._capture(cli.main, ['clean', *args, '--step', 's1'])
        self.assertEqual(code, 0, err)
        self._capture(cli.main, ['merge', *args[:-1]])
        code, out, err = self._capture(cli.main, ['merge', *args])
        self.assertEqual(code, 0, err)
        self.assertIn('MERGE applied', out)
        self.assertIn('s2: a.txt\ns3: b.txt', out)
        git = wt._git

        def fail_last(root, *cmd, **kwargs):
            if cmd[:2] == ('worktree', 'remove') and cmd[-1] == state['worktrees'][2]['path']:
                raise wt.WorktreeError('interrupted')
            return git(root, *cmd, **kwargs)

        self._capture(cli.main, ['clean', *args[:-1]])
        with patch.object(wt, '_git', side_effect=fail_last):
            code, out, err = self._capture(cli.main, ['clean', *args])
        self.assertIn('interrupted', err)
        self.assertEqual(json.loads(path.read_text())['cleaned_steps'], ['s1', 's2'])
        self._capture(cli.main, ['clean', *args[:-1]])
        code, out, err = self._capture(cli.main, ['clean', *args])
        self.assertEqual(code, 0, err)
        self.assertEqual(out.strip(), 'CLEANED: s3')

    def test_merge_and_clean_lock_parallel_state_from_load_through_save(self):
        repo = self._git_repo()
        state = self._predicted(repo, self._head(repo), {'a': {'a.txt': 'edited'}})
        path = self.root / 'state'
        path.write_text(json.dumps(state), encoding='utf-8')
        key = 'run-parallel-' + hashlib.sha256(str(path.resolve()).encode()).hexdigest()
        lock = Path(tempfile.gettempdir()) / ('orche-lock-' + orch.safe_key(key) + '.lock')
        load, save = orch._load_parallel_state, orch.atomic_write

        def checked(fn):
            def call(*args):
                self.assertTrue(is_locked(lock))
                return fn(*args)
            return call

        for command in ('merge', 'clean'):
            self._capture(cli.main, [command, '--state', str(path)])
            with patch.object(parallel_run, '_load_parallel_state', side_effect=checked(load)) as read, \
                    patch.object(orch, 'atomic_write', side_effect=checked(save)) as write:
                code, out, err = self._capture(cli.main, [command, '--state', str(path), '--approve'])
                self.assertEqual(code, 0, out + err)
                read.assert_called_once()
                write.assert_called_once()
            self.assertFalse(is_locked(lock))

    def test_cli_merge_and_clean_flow(self):
        repo = self._git_repo()
        base = self._head(repo)
        log = self.root / 'cli_events.log'
        FakeAdapter.script = str(self._parallel_script(log, sleep=0.0))
        plan = self._plan([self._pstep('s1')], repo,
                          worktree_root=str(self.root / 'wts'))
        state = self.root / 'state.json'
        code, out, err = self._capture(
            cli.main, ['run-parallel', '--plan', str(plan), '--state', str(state),
                       '--run-id', 'rcli', '--max-parallel', '1', '--timeout', '60'])
        self.assertEqual(code, 0, out + err)
        self.launcher.wait_idle()
        worktree_path = Path(json.loads(state.read_text(encoding='utf-8'))['worktrees'][0]['path'])

        code, out, err = self._capture(cli.main, ['merge', '--state', str(state)])
        self.assertEqual(code, 0, out + err)
        self.assertTrue(out.startswith('MERGE preview'), out)
        self.assertFalse((repo / 'step-s1.txt').exists())
        self.assertEqual(self._head(repo), base)
        self.assertEqual(self._git(repo, 'status', '--porcelain').stdout, '')

        code, out, err = self._capture(cli.main, ['merge', '--state', str(state), '--approve'])
        self.assertEqual(code, 0, out + err)
        self.assertTrue(out.startswith('MERGE applied'), out)
        self.assertEqual((repo / 'step-s1.txt').read_text(encoding='utf-8'), 's1\n')
        self.assertEqual(self._head(repo), base)
        saved = json.loads(state.read_text(encoding='utf-8'))
        self.assertEqual(saved['merged_steps'], ['s1'])

        code, out, err = self._capture(cli.main, ['clean', '--state', str(state)])
        self.assertEqual(code, 0, out + err)
        self.assertTrue(out.startswith('CLEAN preview'), out)
        self.assertTrue(worktree_path.exists())

        code, out, err = self._capture(cli.main, ['clean', '--state', str(state), '--approve'])
        self.assertEqual(code, 0, out + err)
        self.assertEqual(out.strip(), 'CLEANED: s1')
        self.assertFalse(worktree_path.exists())
        self.assertNotIn('liteorche/rcli/s1', self._git(repo, 'branch', '--list').stdout)
        saved = json.loads(state.read_text(encoding='utf-8'))
        self.assertEqual(saved['cleaned_steps'], ['s1'])

    def test_cli_clean_rejects_unmerged_worktree(self):
        repo = self._git_repo()
        base = self._head(repo)
        state = self._predicted(repo, base, {'s1': {'a.txt': 'changed\n'}})
        state_path = self.root / 'manual_state.json'
        state_path.write_text(json.dumps(state), encoding='utf-8')
        self._capture(cli.main, ['clean', '--state', str(state_path)])
        code, out, err = self._capture(cli.main, ['clean', '--state', str(state_path), '--approve'])
        self.assertEqual(code, 2)
        self.assertIn('Unmerged', err)
        self.assertTrue(Path(state['worktrees'][0]['path']).exists())


if __name__ == '__main__':
    unittest.main()
