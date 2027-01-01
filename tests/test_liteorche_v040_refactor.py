"""Regression tests for the v0.3.2 global-state and CLI-decoupling pass."""

import ast
from argparse import Namespace
from contextlib import redirect_stderr, redirect_stdout
import io
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch

SCRIPTS = Path(__file__).resolve().parents[1] / 'skills' / 'orche-lite' / 'scripts'
sys.path.insert(0, str(SCRIPTS))
try:
    from liteorche import (cli, git_checks, orchestration as orch, parallel_run,
                           platform_compat as pc, runtime as rt, supervisor,
                           worktrees as wt)
    from liteorche.git_checks import GitError
finally:
    sys.path.pop(0)

GIT = shutil.which('git') or 'git'


def run_git(cwd, *args, check=True):
    return subprocess.run([GIT, *args], cwd=str(cwd), env=pc.clean_env(),
                          capture_output=True, text=True, check=check)


class RefactorTestBase(unittest.TestCase):
    def setUp(self):
        probes = patch.object(cli.usage, 'load_and_run_usage_probes', return_value=[])
        probes.start()
        self.addCleanup(probes.stop)
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        home = patch.dict(os.environ, {'LITEORCHE_HOME': str(self.root / 'liteorche')})
        home.start()
        self.addCleanup(home.stop)

    def repo(self, name='repo'):
        path = self.root / name
        path.mkdir()
        run_git(path, 'init', '-q')
        run_git(path, 'config', 'user.name', 'Test')
        run_git(path, 'config', 'user.email', 'test@example.com')
        run_git(path, 'config', 'commit.gpgsign', 'false')
        (path / 'a.txt').write_text('base\n', encoding='utf-8')
        run_git(path, 'add', 'a.txt')
        run_git(path, 'commit', '-q', '-m', 'init')
        return path

    def capture(self, func, *args, **kwargs):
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


class GlobalStateTests(RefactorTestBase):
    def test_no_chdir_temp_env_or_core_prints(self):
        self.assertFalse(hasattr(orch, '_temp_env'))
        self.assertFalse(hasattr(orch, 'working_dir'))
        source = Path(orch.__file__).read_text(encoding='utf-8')
        self.assertNotIn('os.chdir', source)
        for module in (git_checks, orch, parallel_run):
            tree = ast.parse(Path(module.__file__).read_text(encoding='utf-8'))
            prints = [node for node in ast.walk(tree)
                      if isinstance(node, ast.Call) and isinstance(node.func, ast.Name)
                      and node.func.id == 'print']
            self.assertEqual(prints, [], module.__file__)

    def test_calls_do_not_change_cwd_or_environ(self):
        repo = self.repo()
        before = dict(os.environ)
        with patch.dict(os.environ, {'GIT_DIR': str(self.root / 'other'),
                                     'GIT_INDEX_FILE': str(self.root / 'index')}), \
             patch.object(os, 'chdir', side_effect=AssertionError('chdir called')):
            snapshot = orch.snapshot(cwd=repo)
            self.assertTrue(snapshot['git'])
            self.assertEqual(orch.check_files(snapshot, ['a.txt'], True, False, cwd=repo)[1], 0)
            rc, output = orch.run_verify(
                [sys.executable, '-c', 'import os; print(os.environ.get("GIT_DIR"))'],
                repo, timeout=10, env={'CUSTOM': '1'})
        self.assertEqual(rc, 0)
        self.assertEqual(output, 'None')
        self.assertEqual(before, dict(os.environ))

    def test_git_checks_explicit_cwd_and_env(self):
        repo = self.repo()
        other = self.root / 'other'
        other.mkdir()
        head = run_git(repo, 'rev-parse', 'HEAD').stdout.strip()
        with patch.dict(os.environ, {'GIT_DIR': str(other)}):
            self.assertTrue(git_checks.in_git_repo(cwd=repo))
            self.assertEqual(git_checks.git_head(cwd=repo), head)
            self.assertEqual(git_checks.git_root(cwd=repo), str(repo))
            self.assertEqual(git_checks.git_status_paths(cwd=repo), set())
            self.assertEqual(git_checks.staged_entries(cwd=repo), {})
            self.assertEqual(git_checks.committed_paths(head, head, cwd=repo), set())
            snap = git_checks.snapshot(cwd=repo, env={'GIT_WORK_TREE': str(other)})
            self.assertEqual(snap['head'], head)
            self.assertEqual(orch.snapshot(cwd=repo), snap)

        completed = subprocess.CompletedProcess([], 0, stdout='true\n', stderr='')
        with patch.object(git_checks, 'resolve_safe_executable', return_value=GIT), \
             patch.object(git_checks.subprocess, 'run', return_value=completed) as run:
            git_checks.git('status', cwd=repo, env={'CUSTOM': '1', 'GIT_DIR': 'bad'})
        kwargs = run.call_args.kwargs
        self.assertEqual(kwargs['cwd'], str(repo))
        self.assertNotIn('GIT_DIR', kwargs['env'])
        self.assertEqual(kwargs['env']['CUSTOM'], '1')

    def test_prepare_launch_uses_worker_store_root(self):
        repo = self.repo()
        explicit = self.root / 'explicit-store'
        other = self.root / 'other-home'
        store = rt.WorkerStore(explicit, 'run1', 'worker1')
        self.assertEqual(store.root, explicit)
        profile = {'provider': 'claude', 'model': 'm', 'args': []}
        with patch.dict(os.environ, {'LITEORCHE_HOME': str(other)}), \
             patch.object(rt, 'resolve_safe_executable', return_value='/bin/claude'):
            data = rt.prepare_launch(
                store, 'a1', 'prompt', {'provider': 'claude', 'cwd': str(repo)},
                profile=profile)
        self.assertEqual(data['store_root'], str(explicit.resolve()))
        self.assertEqual(data['usage_root'], str(explicit.resolve()))

    def test_runtime_root_explicit_home_and_env(self):
        home = self.root / 'home'
        home.mkdir()
        self.assertEqual(rt.runtime_root(home=home), home / '.liteorche')
        explicit = self.root / 'explicit'
        self.assertEqual(rt.runtime_root(env={'LITEORCHE_HOME': str(explicit)}), explicit)
        self.assertEqual(rt.runtime_root(explicit), explicit)
        store = rt.WorkerStore(None, 'run', 'worker', home=home)
        self.assertEqual(store.worker_dir,
                         home / '.liteorche' / 'runs' / 'run' / 'workers' / 'worker')


class GitErrorTests(RefactorTestBase):
    def test_git_raises_giterror_and_cli_exits_one(self):
        failed = subprocess.CompletedProcess([], 1, stdout='', stderr='boom')
        with patch.object(git_checks, 'resolve_safe_executable', return_value=GIT), \
             patch.object(git_checks.subprocess, 'run', return_value=failed):
            with self.assertRaises(GitError) as ctx:
                git_checks.git('status')
        self.assertEqual(ctx.exception.returncode, 1)
        self.assertIn('git status failed: boom', str(ctx.exception))

        snap_file = self.root / 'snap.json'
        snap_file.write_text(json.dumps({'git': True, 'head': 'old', 'index': {}, 'files': {}}),
                             encoding='utf-8')
        with patch.object(git_checks, 'resolve_safe_executable', return_value=GIT), \
             patch.object(git_checks.subprocess, 'run', return_value=failed):
            code, out, err = self.capture(
                cli.main, ['check-files', '--snapshot', str(snap_file), '--no-commit'])
        self.assertEqual(code, 1)
        self.assertIn('git rev-parse --show-toplevel failed: boom', err)

    def test_run_records_giterror_as_failed_and_resume_refuses(self):
        repo = self.repo()
        plan = self.root / 'plan.json'
        plan.write_text(json.dumps({
            'cwd': str(repo),
            'steps': [{'step_id': 's1', 'title': 't', 'provider': 'fake',
                       'brief': 'do', 'allow': []}],
        }), encoding='utf-8')
        state = self.root / 'state.json'
        run = orch.Run(plan, state, 'rgit')
        with patch.object(run, 'run_step', side_effect=GitError('git boom')):
            with self.assertRaises(GitError):
                run.execute(out=io.StringIO().write)
        saved = json.loads(state.read_text(encoding='utf-8'))
        self.assertEqual(saved['steps']['s1']['status'], 'FAILED')
        self.assertEqual(saved['stop_reason'], 'failed')
        self.assertIn('git boom', saved['steps']['s1']['error'])

        code, out, _ = self.capture(run.execute, out=io.StringIO().write)
        self.assertEqual(code, 1)
        saved = json.loads(state.read_text(encoding='utf-8'))
        self.assertEqual(saved['steps']['s1']['status'], 'FAILED')
        self.assertIn('refusing to relaunch', saved['steps']['s1']['error'])

    def test_cli_run_sends_giterror_to_stderr_with_exit_one(self):
        repo = self.repo()
        plan = self.root / 'plan.json'
        plan.write_text(json.dumps({
            'cwd': str(repo),
            'steps': [{'step_id': 's1', 'title': 't', 'provider': 'fake',
                       'brief': 'do', 'allow': []}],
        }), encoding='utf-8')
        state = self.root / 'state.json'
        with patch.object(orch.Run, 'run_step', side_effect=GitError('git boom')):
            code, out, err = self.capture(
                cli.main, ['run', '--plan', str(plan), '--state', str(state)])
        self.assertEqual(code, 1)
        self.assertIn('git boom', err)
        saved = json.loads(state.read_text(encoding='utf-8'))
        self.assertEqual(saved['steps']['s1']['status'], 'FAILED')
        self.assertIn('git boom', saved['steps']['s1']['error'])

    def test_parallel_start_records_giterror_as_failed(self):
        repo = self.repo()
        plan = self.root / 'parallel.json'
        plan.write_text(json.dumps({
            'cwd': str(repo),
            'steps': [{'step_id': 's1', 'title': 't', 'provider': 'fake',
                       'brief': 'do', 'allow': ['a.txt']}],
        }), encoding='utf-8')
        state = self.root / 'state.json'
        run = parallel_run.ParallelRun(plan, state, 'rpar')
        row = run.state['steps']['s1']
        with patch.object(wt, 'create_worktree', side_effect=GitError('git boom')):
            with self.assertRaises(GitError):
                run._start_step(wt, run.steps[0], row)
        self.assertEqual(row['status'], 'FAILED')
        self.assertIn('git boom', row['error'])
        saved = json.loads(state.read_text(encoding='utf-8'))
        self.assertEqual(saved['steps']['s1']['status'], 'FAILED')

    def test_parallel_observe_giterror_saved_for_that_step_only(self):
        repo = self.repo()
        plan = self.root / 'observe.json'
        plan.write_text(json.dumps({
            'cwd': str(repo),
            'steps': [{'step_id': 's1', 'title': 't', 'provider': 'fake',
                       'brief': 'do', 'allow': ['a.txt']}],
        }), encoding='utf-8')
        state = self.root / 'observe_state.json'
        run = parallel_run.ParallelRun(plan, state, 'robs')
        row = run.state['steps']['s1']
        row.update(worker_id='w1', worktree_path=str(repo), status='RUNNING')
        reply = 'ID: s1\nStatus: done\nVerification: pass\n'
        with patch.object(orch, 'recover', return_value=Mock()), \
             patch.object(orch, 'current', return_value={'status': rt.COMPLETED}), \
             patch.object(orch, 'extract_reply', return_value=reply), \
             patch.object(orch, 'check_files', side_effect=GitError('git check boom')):
            run._observe_step(run.steps[0], row)
        self.assertEqual(row['status'], 'FAILED')
        self.assertIn('git check boom', row['error'])
        saved = json.loads(state.read_text(encoding='utf-8'))
        self.assertEqual(saved['steps']['s1']['status'], 'FAILED')
        self.assertIn('git check boom', saved['steps']['s1']['error'])

    def test_parallel_final_recheck_giterror_saved_for_that_step_only(self):
        repo = self.repo()
        base = run_git(repo, 'rev-parse', 'HEAD').stdout.strip()
        plan = self.root / 'final_git.json'
        plan.write_text(json.dumps({
            'cwd': str(repo),
            'steps': [{'step_id': 's1', 'title': 't', 'provider': 'fake',
                       'brief': 'do', 'allow': ['a.txt']}],
        }), encoding='utf-8')
        state = self.root / 'final_git_state.json'
        run = parallel_run.ParallelRun(plan, state, 'rfg')
        row = run.state['steps']['s1']
        row['status'] = 'DONE'
        run.state['worktrees'] = [
            {'step_id': 's1', 'path': str(repo), 'branch': 'b', 'base_sha': base}]
        run.save()
        with patch.object(orch, 'git_head', side_effect=GitError('git head boom')):
            rc = run.execute(out=lambda text: None)
        self.assertEqual(rc, 1)
        saved = json.loads(state.read_text(encoding='utf-8'))
        self.assertEqual(saved['steps']['s1']['status'], 'FAILED')
        self.assertIn('git head boom', saved['steps']['s1']['error'])
        self.assertEqual(saved['prediction']['worktrees'], {})

        # Re-run through the CLI boundary: the failed step stays saved, output names it.
        saved['steps']['s1'].update(status='DONE', error='')
        state.write_text(json.dumps(saved), encoding='utf-8')
        with patch.object(orch, 'git_head', side_effect=GitError('git head boom')):
            code, out, err = self.capture(
                cli.main, ['run-parallel', '--plan', str(plan), '--state', str(state),
                           '--run-id', 'rfg'])
        self.assertEqual(code, 1)
        self.assertIn('git head boom', out)
        saved = json.loads(state.read_text(encoding='utf-8'))
        self.assertEqual(saved['steps']['s1']['status'], 'FAILED')


class EnvMergeTests(RefactorTestBase):
    def test_clean_env_defaults_only_python_stdio_to_utf8(self):
        env = pc.clean_env(base={})
        self.assertEqual(env['PYTHONIOENCODING'], 'utf-8')
        self.assertNotIn('PYTHONUTF8', env)
        for value in ('cp949', ''):
            env = pc.clean_env({'PYTHONIOENCODING': value}, base={})
            self.assertEqual(env['PYTHONIOENCODING'], value)
        env = pc.clean_env(base={'PythonIOEncoding': 'cp949'}, case_insensitive=True)
        self.assertNotIn('PYTHONIOENCODING', env)
        self.assertEqual(env['PythonIOEncoding'], 'cp949')

    def test_clean_env_defaults_bytecode_setting_only_when_absent(self):
        key = 'PYTHONDONTWRITEBYTECODE'
        self.assertEqual(pc.clean_env(base={})[key], '1')
        self.assertEqual(pc.clean_env(base={key: ''})[key], '')
        self.assertEqual(pc.clean_env({key: '0'}, base={})[key], '0')
        merged = pc.clean_env({key.lower(): ''}, base={key: '0'}, case_insensitive=True)
        self.assertEqual(merged[key.lower()], '')
        self.assertNotIn(key, merged)
        self.assertNotIn(key, pc.clean_env(base={key.lower(): '0'}, case_insensitive=False))

    def test_clean_env_strips_git_and_merges_case_insensitively(self):
        base = {'GIT_DIR': 'x', 'PATH': '/bin', 'Path': '/old', 'KEEP': '1'}
        merged = pc.clean_env({'Path': '/new', 'GIT_INDEX_FILE': 'bad', 'EXTRA': '2'},
                              base=base, case_insensitive=True)
        self.assertFalse([key for key in merged if key.upper().startswith('GIT_')])
        path_keys = [key for key in merged if key.casefold() == 'path']
        self.assertEqual(path_keys, ['Path'])
        self.assertEqual(merged['Path'], '/new')
        self.assertEqual((merged['KEEP'], merged['EXTRA']), ('1', '2'))

        case_sensitive = pc.merge_env({'PATH': '/a'}, {'Path': '/b'}, case_insensitive=False)
        self.assertEqual(case_sensitive, {'PATH': '/a', 'Path': '/b'})

    def test_launch_detached_supervisor_passes_clean_merged_env(self):
        config = self.root / 'config.json'
        config.write_text(json.dumps({'attempt_id': 'a1'}), encoding='utf-8')
        store = Mock()
        store.read_state.return_value = {'attempt_id': 'a1', 'status': rt.COMPLETED}
        proc = Mock()
        proc.poll.return_value = None
        with patch.dict(os.environ, {'GIT_DIR': 'bad', 'KEEP': 'yes'}), \
             patch.object(supervisor, 'detached_popen', return_value=proc) as spawn:
            supervisor.launch_detached_supervisor(
                sys.executable, 'liteorche.supervisor', config, store,
                env={'CUSTOM': '1', 'GIT_WORK_TREE': 'bad'})
            self.assertEqual(os.environ['GIT_DIR'], 'bad')
        child_env = spawn.call_args.kwargs['env']
        self.assertFalse([key for key in child_env if key.upper().startswith('GIT_')])
        self.assertEqual(child_env['CUSTOM'], '1')
        self.assertEqual(child_env['KEEP'], 'yes')

    def test_verify_cmd_strips_git_and_applies_overrides(self):
        repo = self.repo()
        code = ('import json, os\n'
                'print(json.dumps({"git": os.environ.get("GIT_DIR"), '
                '"index": os.environ.get("GIT_INDEX_FILE"), "custom": os.environ.get("CUSTOM")}))\n')
        with patch.dict(os.environ, {'GIT_DIR': 'bad'}):
            rc, output = orch.run_verify(
                [sys.executable, '-c', code], repo, timeout=10,
                env={'CUSTOM': 'ok', 'GIT_INDEX_FILE': 'bad'})
        self.assertEqual(rc, 0)
        self.assertEqual(json.loads(output), {'git': None, 'index': None, 'custom': 'ok'})


class ParallelAndDryRunTests(RefactorTestBase):
    def plan(self, repo, step=None, name='plan.json'):
        doc = {'cwd': str(repo), 'steps': [step or {
            'step_id': 's1', 'title': 't', 'provider': 'fake',
            'brief': 'do', 'allow': ['a.txt']} ]}
        path = self.root / name
        path.write_text(json.dumps(doc), encoding='utf-8')
        return path

    def test_parallel_no_commit_validation_default_and_file_check(self):
        repo = self.repo()
        base = run_git(repo, 'rev-parse', 'HEAD').stdout.strip()
        bad = self.plan(repo, {'step_id': 's1', 'title': 't', 'provider': 'fake',
                               'brief': 'do', 'allow': [], 'no_commit': 'yes'}, 'bad.json')
        with self.assertRaises(orch.RunError) as ctx:
            parallel_run.ParallelRun(bad, self.root / 'bad_state.json', 'rbad')
        self.assertEqual(ctx.exception.code, 2)
        self.assertIn('no_commit must be boolean', str(ctx.exception))

        default_plan = self.plan(repo, name='default.json')
        default_run = parallel_run.ParallelRun(default_plan, self.root / 'default_state.json', 'rdef')
        self.assertTrue(default_run.steps[0]['no_commit'])
        allow_plan = self.plan(repo, {'step_id': 's1', 'title': 't', 'provider': 'fake',
                                      'brief': 'do', 'allow': ['a.txt'],
                                      'no_commit': False}, 'allow.json')
        allow_run = parallel_run.ParallelRun(allow_plan, self.root / 'allow_state.json', 'rallow')
        self.assertFalse(allow_run.steps[0]['no_commit'])
        self.assertEqual((default_run.base_sha, allow_run.base_sha), (base, base))

        (repo / 'a.txt').write_text('changed\n', encoding='utf-8')
        run_git(repo, 'add', 'a.txt')
        run_git(repo, 'commit', '-q', '-m', 'worker commit')
        reply = 'ID: s1\nStatus: done\nVerification: pass\n'
        for run in (default_run, allow_run):
            row = run.state['steps']['s1']
            row.update(worker_id='w1', worktree_path=str(repo), status='RUNNING')
            store = Mock()
            with patch.object(orch, 'recover', return_value=store), \
                 patch.object(orch, 'current', return_value={'status': rt.COMPLETED}), \
                 patch.object(orch, 'extract_reply', return_value=reply), \
                 patch.object(orch, 'archive_quietly', return_value=(True, '')):
                run._observe_step(run.steps[0], row)
        failed = default_run.state['steps']['s1']
        allowed = allow_run.state['steps']['s1']
        self.assertEqual(failed['status'], 'FAILED')
        self.assertEqual(failed['error'], 'UNEXPECTED_COMMIT')
        self.assertEqual(allowed['status'], 'DONE')

    def test_parallel_final_recheck_blocks_no_commit_violation(self):
        repo = self.repo()
        base = run_git(repo, 'rev-parse', 'HEAD').stdout.strip()
        plan = self.plan(repo, name='final.json')
        run = parallel_run.ParallelRun(plan, self.root / 'final_state.json', 'rfinal')
        row = run.state['steps']['s1']
        row['status'] = 'DONE'
        run.state['worktrees'] = [
            {'step_id': 's1', 'path': str(repo), 'branch': 'b', 'base_sha': base}]
        (repo / 'a.txt').write_text('late\n', encoding='utf-8')
        run_git(repo, 'add', 'a.txt')
        run_git(repo, 'commit', '-q', '-m', 'late commit')
        prediction = {
            'method': 'merge-tree', 'base_sha': base, 'has_conflicts': False,
            'conflicts': [], 'predicted_tree_sha': None, 'warning': '',
            'worktrees': {'s1': {'tree_sha': 't', 'changed_files': [],
                                 'branch': 'b', 'path': str(repo)}},
        }
        with patch.object(wt, 'predict_conflicts', return_value=prediction):
            rc = run.execute(out=lambda text: None)
        self.assertEqual(rc, 1)
        self.assertEqual(row['status'], 'FAILED')
        self.assertEqual(row['error'], 'UNEXPECTED_COMMIT')

    def test_batch_wait_accepts_output_callback_without_stdout(self):
        brief = self.root / 'brief.txt'
        brief.write_text('do', encoding='utf-8')
        spec = self.root / 'batch.json'
        spec.write_text(json.dumps({
            'batch_index': 1,
            'steps': [{'step_id': 's1', 'kind': 'impl', 'title': 't',
                       'provider': 'fake', 'brief_file': str(brief),
                       'cwd': str(self.root), 'allow': []}],
        }), encoding='utf-8')
        args = Namespace(run_id='rbatch', spec=spec,
                         state=self.root / 'batch_state.json', timeout=5)
        batch = orch.Batch(args)
        cwd = batch.config['s1']['cwd']
        batch.state['cwd_snapshots'][cwd] = {'git': False}
        batch.steps['s1']['status'] = 'DONE'
        collected = []
        out = io.StringIO()
        with redirect_stdout(out):
            rc = batch.wait(1, out=collected.append)
        self.assertEqual(rc, 0)
        self.assertEqual(out.getvalue(), '')
        self.assertEqual(len(collected), 1)
        self.assertIn('s1 DONE', collected[0])
        out = io.StringIO()
        with redirect_stdout(out):
            self.assertEqual(batch.wait(1), 0)
        self.assertEqual(out.getvalue(), '')

    def test_run_step_env_is_validated_and_passed_to_workers(self):
        repo = self.repo()
        bad_envs = ({'GIT_DIR': 'x'}, {'PATH': '/tmp'}, {'LD_PRELOAD': 'x'}, {'1BAD': 'x'})
        for index, env in enumerate(bad_envs):
            with self.subTest(env=env):
                bad = self.plan(repo, {'step_id': 's1', 'title': 't', 'provider': 'fake',
                                       'brief': 'do', 'allow': [], 'env': env},
                                'bad_env_%d.json' % index)
                with self.assertRaises(ValueError) as ctx:
                    orch.Run(bad, self.root / ('bad_env_%d_state.json' % index))
                self.assertIn('Unsafe environment key or value', str(ctx.exception))

        plan = self.plan(repo, {'step_id': 's1', 'title': 't', 'provider': 'fake',
                                'brief': 'do', 'allow': [], 'env': {'CUSTOM': 'ok'}},
                         'good_env.json')
        run = orch.Run(plan, self.root / 'good_env_state.json', 'renv')
        step = run.steps[0]
        row = run.state['steps']['s1']
        with patch.object(orch, 'dispatch', return_value='w') as dispatch:
            worker = run.start_worker_phase(
                step, row, 'impl', 's1', 't', 'fake', 'do', 'impl')
        self.assertEqual(worker, 'w')
        self.assertEqual(dispatch.call_args.kwargs['env'], {'CUSTOM': 'ok'})

    def test_run_dry_run_validates_and_returns_output(self):
        missing = self.plan(self.root / 'missing', name='missing.json')
        with self.assertRaises(ValueError) as ctx:
            orch.Run(missing, self.root / 'missing_state.json')
        self.assertIn('cwd does not exist', str(ctx.exception))

        repo = self.repo()
        plan = self.plan(repo, {'step_id': 's1', 'title': 't', 'provider': 'fake',
                                'brief': 'do', 'allow': ['a.txt'],
                                'verify_cmd': ['echo', 'ok'], 'review': True,
                                'review_provider': 'fake'})
        state = self.root / 'dry_state.json'
        run = orch.Run(plan, state, 'rdry')
        out = io.StringIO()
        with redirect_stdout(out):
            text = run.dry_run()
        self.assertEqual(out.getvalue(), '')
        self.assertIn('STEP | PROFILE | VERIFY | REVIEW | CHECKPOINT', text)
        self.assertIn('s1 | fake | echo ok | yes (fake) | no', text)
        self.assertFalse(state.exists())
        collected = []
        self.assertEqual(run.dry_run(out=collected.append), text)
        self.assertEqual(collected, [text])

    def test_parallel_dry_run_returns_output_without_writing(self):
        repo = self.repo()
        plan = self.plan(repo)
        state = self.root / 'parallel_dry_state.json'
        run = parallel_run.ParallelRun(plan, state, 'rpdry')
        out = io.StringIO()
        with redirect_stdout(out):
            text = run.dry_run()
        self.assertEqual(out.getvalue(), '')
        self.assertIn('PARALLEL RUN: rpdry', text)
        self.assertIn('liteorche/rpdry/s1', text)
        self.assertIn('none (unverified)', text)
        sequential = orch.Run(plan, state, 'rdry')
        self.assertIn('none (unverified)', sequential.dry_run())
        sequential.steps[0]['read_only'] = True
        self.assertNotIn('unverified', sequential.dry_run())
        self.assertFalse(state.exists())
        collected = []
        self.assertEqual(run.dry_run(out=collected.append), text)
        self.assertEqual(collected, [text])

    def test_run_execute_supports_out_callback_without_stdout(self):
        repo = self.repo()
        plan = self.plan(repo)
        run = orch.Run(plan, self.root / 'out_state.json', 'rout')
        collected = []
        out = io.StringIO()
        with patch.object(run, 'run_step', lambda step, row: None), redirect_stdout(out):
            rc = run.execute(out=collected.append)
        self.assertEqual(rc, 0)
        self.assertEqual(out.getvalue(), '')
        self.assertEqual(len(collected), 1)
        self.assertIn('RUN: rout', collected[0])

        run_no_out = orch.Run(plan, self.root / 'out_state2.json', 'rout2')
        out = io.StringIO()
        with patch.object(run_no_out, 'run_step', lambda step, row: None), redirect_stdout(out):
            self.assertEqual(run_no_out.execute(), 0)
        self.assertEqual(out.getvalue(), '')


if __name__ == '__main__':
    unittest.main()
