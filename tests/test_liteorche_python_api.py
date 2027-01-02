"""Public Python API: exports, results, errors, pass-through and safety."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
import json
import os
import random
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

SCRIPTS = Path(__file__).resolve().parents[1] / 'skills' / 'orche-lite' / 'scripts'
sys.path.insert(0, str(SCRIPTS))
try:
    import liteorche
    from liteorche import api, cli, orchestration as orch, parallel_run
    from liteorche import runtime as rt, worktrees as wt
    from liteorche.api import (ApiTimeoutError, ApprovalRequiredError, InvalidRequestError,
                               LiteOrcheError, WorkerFailedError)
finally:
    sys.path.pop(0)

EXPECTED = {'ask', 'debate', 'run', 'run_parallel', 'wait', 'inspect', 'reply',
            'approve', 'cancel', 'merge', 'clean'}


class PythonApiTestBase(unittest.TestCase):
    def setUp(self):
        probes = patch.object(cli.usage, 'load_and_run_usage_probes', return_value=[])
        probes.start()
        self.addCleanup(probes.stop)
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.home = self.root / 'home'
        self.home.mkdir()
        env = patch.dict(os.environ, LITEORCHE_HOME=str(self.home))
        env.start()
        self.addCleanup(env.stop)

    def mock(self, module, name, **kwargs):
        target = patch.object(module, name, **kwargs)
        self.addCleanup(target.stop)
        return target.start()

    def worker(self, status, worker_id='w', run_id='r', **state):
        store = rt.WorkerStore(None, run_id, worker_id)
        store.write_state(dict(status=status, attempt_id='a', **state))
        return store

    def capture(self, func, *args, **kwargs):
        out, err = StringIO(), StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            try:
                code = func(*args, **kwargs)
            except SystemExit as exc:
                code = exc.code
        return code, out.getvalue(), err.getvalue()

    def git(self, cwd, *args):
        return subprocess.run(['git', *args], cwd=str(cwd), capture_output=True, text=True,
                              check=True, env={k: v for k, v in os.environ.items()
                                               if not k.upper().startswith('GIT_')})

    def repo(self):
        repo = self.root / 'repo'
        repo.mkdir()
        self.git(repo, 'init', '-q')
        self.git(repo, 'config', 'user.email', 'test@example.invalid')
        self.git(repo, 'config', 'user.name', 'Test')
        (repo / 'a.txt').write_text('base\n', encoding='utf-8')
        self.git(repo, 'add', 'a.txt')
        self.git(repo, 'commit', '-q', '-m', 'base')
        return repo

    def predicted(self, repo, files, run_id='run-1'):
        base = self.git(repo, 'rev-parse', 'HEAD').stdout.strip()
        worktrees = []
        for sid, edits in files.items():
            info = wt.create_worktree(repo, run_id, sid, base,
                                      worktree_root=self.root / 'wts')
            for name, text in edits.items():
                (Path(info['path']) / name).write_text(text, encoding='utf-8')
            worktrees.append(info)
        prediction = wt.predict_conflicts(repo, base, worktrees)
        state = {
            'run_id': run_id, 'plan_sha256': 'x', 'repo_root': str(repo),
            'base_sha': base, 'max_parallel': 3, 'started_at': '2000',
            'worktrees': worktrees,
            'steps': {sid: {'status': 'DONE', 'agent_id': '', 'worker_id': '',
                            'attempt_id': '', 'worktree_path': '', 'branch': '',
                            'setup_done': True, 'reply_summary': '', 'archived': False,
                            'error': ''} for sid in files},
            'prediction': prediction, 'merged_steps': [], 'cleaned_steps': [],
        }
        path = self.root / (run_id + '_state.json')
        path.write_text(json.dumps(state), encoding='utf-8')
        return state, path


class ImportAndSurfaceTests(PythonApiTestBase):
    def test_import_exports_exactly_and_has_no_side_effects(self):
        outside = self.root / 'outside'
        outside.mkdir()
        fresh_home = self.root / 'fresh-home'
        env = os.environ.copy()
        env.pop('PYTHONPATH', None)
        env['PYTHONPATH'] = str(SCRIPTS)
        env['LITEORCHE_HOME'] = str(fresh_home)
        env['PYTHONDONTWRITEBYTECODE'] = '1'
        code = (
            'import liteorche\n'
            'print(",".join(liteorche.__all__))\n'
            'print(",".join(sorted(n for n in dir(liteorche) if not n.startswith("_"))))\n'
        )
        result = subprocess.run([sys.executable, '-c', code], cwd=str(outside),
                                env=env, capture_output=True, text=True, timeout=15)
        self.assertEqual(result.returncode, 0, result.stderr)
        lines = result.stdout.strip().splitlines()
        self.assertEqual(set(lines[0].split(',')), EXPECTED)
        self.assertEqual(set(lines[1].split(',')), EXPECTED)
        self.assertFalse(fresh_home.exists())

        module = subprocess.run(
            [sys.executable, '-m', 'liteorche', '--help'], cwd=str(outside),
            env=env, capture_output=True, text=True, timeout=15)
        self.assertEqual(module.returncode, 0, module.stderr)
        self.assertIn('doctor', module.stdout)

    def test_no_py_subcommand(self):
        code, out, err = self.capture(cli.main, ['py'])
        self.assertEqual(code, 2)
        self.assertIn('invalid choice', err)


class ResultParityTests(PythonApiTestBase):
    def test_worker_results_match_cli_json(self):
        self.worker(rt.COMPLETED, last_message='hello')
        code, out, err = self.capture(cli.main, ['inspect', 'w', '--json'])
        self.assertEqual(code, 0, err)
        self.assertEqual(liteorche.inspect('w'), json.loads(out)['result'])
        code, out, err = self.capture(cli.main, ['wait', 'w', '--json'])
        self.assertEqual(code, 0, err)
        self.assertEqual(liteorche.wait('w'), json.loads(out)['result'])
        code, out, err = self.capture(cli.main, ['reply', 'w', '--json'])
        self.assertEqual(code, 0, err)
        self.assertEqual(liteorche.reply('w'), json.loads(out)['result'])

    def test_run_dry_run_and_merge_clean_match_cli_json(self):
        repo = self.repo()
        plan = self.root / 'plan.json'
        plan.write_text(json.dumps({
            'cwd': str(repo),
            'steps': [{'step_id': 's1', 'title': 'Task', 'provider': 'fake',
                       'brief': 'do', 'allow': ['a.txt']}],
        }), encoding='utf-8')
        state = self.root / 'run_state.json'
        api_result = liteorche.run(plan, state, run_id='rdry', dry_run=True)
        code, out, err = self.capture(
            cli.main, ['run', '--plan', str(plan), '--state', str(state),
                       '--run-id', 'rdry', '--dry-run', '--json'])
        self.assertEqual(code, 0, err)
        self.assertEqual(api_result, json.loads(out)['result'])
        self.assertFalse(state.exists())

        _state, path = self.predicted(repo, {'s1': {'a.txt': 'changed\n'}}, 'run-parity')
        api_merge = liteorche.merge(path)
        code, out, err = self.capture(cli.main, ['merge', '--state', str(path), '--json'])
        self.assertEqual(code, 0, err)
        self.assertEqual(api_merge, json.loads(out)['result'])
        api_clean = liteorche.clean(path)
        code, out, err = self.capture(cli.main, ['clean', '--state', str(path), '--json'])
        self.assertEqual(code, 0, err)
        self.assertEqual(api_clean, json.loads(out)['result'])


class WorkerApiTests(PythonApiTestBase):
    def test_approve_signature_and_result(self):
        self.worker(rt.RETRY_WITH_APPROVAL)
        approve = self.mock(api.engine, 'approve')
        result = liteorche.approve('w', 'a', 'p', 'deny')
        self.assertEqual((result['worker_id'], result['decision'],
                          result['approved_attempt_id'], result['approved_request_id']),
                         ('w', 'deny', 'a', 'p'))
        self.assertEqual(approve.call_args.args[1:5], ('a', 'p', 'deny', None))
        liteorche.approve('w', 'a', 'p', 'allow', sandbox='workspace-write')
        self.assertEqual(approve.call_args.args[4], 'workspace-write')

    def test_cancel_and_reply_validation(self):
        self.worker(rt.RETRY_WITH_APPROVAL)
        self.assertEqual(liteorche.cancel('w')['status'], rt.CANCELLED)
        self.worker(rt.COMPLETED, last_message='bad reply')
        with self.assertRaises(InvalidRequestError) as ctx:
            liteorche.reply('w', expect='s1', kind='impl')
        exc = ctx.exception
        self.assertIsInstance(exc, LiteOrcheError)
        self.assertEqual((exc.code, exc.exit_code), ('reply_invalid', 2))
        self.assertFalse(exc.result['valid'])
        self.assertIn('reply validation failed', exc.message)

    def test_ask_generates_run_id_and_passes_cwd_home_env(self):
        home2 = self.root / 'userhome'
        home2.mkdir()
        calls = []

        def dispatch(run_id, spec, prompt, row, save, **kwargs):
            calls.append((run_id, spec, kwargs))
            store = rt.WorkerStore(None, run_id, 'w1', home=kwargs.get('home'),
                                   env=kwargs.get('runtime_env'))
            store.write_state(dict(status=rt.COMPLETED, attempt_id='a1',
                                   last_message='answer'))
            row['worker_id'] = 'w1'
            return 'w1'

        self.mock(api.engine, 'dispatch', side_effect=dispatch)
        result = liteorche.ask('question?', provider='fake', cwd=str(self.root),
                               home=home2)
        self.assertRegex(result['run_id'], r'^r\d{14}-[0-9a-f]{4}$')
        self.assertEqual(result['reply'], 'answer')
        self.assertEqual(result['worker_id'], 'w1')
        self.assertEqual(calls[0][0], result['run_id'])
        self.assertEqual(calls[0][1]['cwd'], str(self.root))
        self.assertEqual(calls[0][2], {'home': home2, 'env': {
            'LITEORCHE_HOME': str(home2 / '.liteorche')}})

        env_root = self.root / 'envroot'
        env = {'LITEORCHE_HOME': str(env_root), 'API_X': '1'}
        calls.clear()
        result2 = liteorche.ask('question?', provider='fake', env=env)
        passed = calls[0][2]
        self.assertEqual(passed['env'], env)
        self.assertTrue(set(os.environ).issubset(passed['runtime_env']))
        self.assertEqual(passed['runtime_env']['LITEORCHE_HOME'], str(env_root))
        self.assertEqual(passed['runtime_env']['API_X'], '1')
        self.assertEqual(result2['reply'], 'answer')
        self.assertNotIn('API_X', os.environ)
        self.assertEqual(os.environ['LITEORCHE_HOME'], str(self.home))

    def test_launch_record_stores_only_env_overlay(self):
        launches = []

        def prepare(store, attempt, prompt, spec, session=None, retry_of=None,
                    sandbox=None, **kwargs):
            return {'run_id': store.run_id, 'worker_id': store.worker_id,
                    'attempt_id': attempt, 'spec': {'read_only': True},
                    'provider_name': 'fake', 'model': None, 'adapter': 'x:y',
                    'cmd': [], 'cwd': str(self.root), 'prompt': prompt,
                    'live_permission': False, 'retry_of': None,
                    'store_root': str(store.root), 'usage_root': str(store.root),
                    'profile_home': None}

        def launch(exe, script, path, store, env=None, ready_timeout=10.0):
            data = json.loads(Path(path).read_text(encoding='utf-8'))
            launches.append((data, env))
            store.write_state(dict(status=rt.COMPLETED, attempt_id=data['attempt_id'],
                                   last_message='answer'))

        self.mock(api.engine, 'prepare_launch', side_effect=prepare)
        self.mock(api.engine, 'launch_detached_supervisor', side_effect=launch)
        before = dict(os.environ)
        with patch.dict(os.environ, {'PARENT_SECRET': 'top-secret-value'}):
            result = liteorche.ask('question?', provider='fake', cwd=self.root,
                                   env={'API_X': '1'})
        self.assertEqual(result['reply'], 'answer')
        data, passed_env = launches[0]
        self.assertEqual(data['env'], {'API_X': '1'})
        self.assertEqual(passed_env, {'API_X': '1'})
        self.assertNotIn('PARENT_SECRET', json.dumps(data))
        self.assertNotIn('top-secret-value', json.dumps(data))
        self.assertEqual(dict(os.environ), before)

    def test_approve_env_reaches_retry_worker(self):
        store = self.worker(rt.RETRY_WITH_APPROVAL, worker_id='w', run_id='r')
        store.write_state(dict(status=rt.RETRY_WITH_APPROVAL, attempt_id='a1',
                               session_id='s1', read_only=False))
        launch = {'run_id': 'r', 'worker_id': 'w', 'attempt_id': 'a1',
                  'provider_name': 'claude', 'live_permission': False,
                  'spec': {'provider': 'claude', 'cwd': str(self.root), 'read_only': False},
                  'profile_home': None, 'env': {'OLD_X': 'old'}}
        (store.worker_dir / 'launch-a1.json').write_text(json.dumps(launch),
                                                        encoding='utf-8')
        launches = []

        def prepare(store_obj, attempt, prompt, spec, session=None, retry_of=None,
                    sandbox=None, **kwargs):
            return {'run_id': store_obj.run_id, 'worker_id': store_obj.worker_id,
                    'attempt_id': attempt, 'spec': spec, 'provider_name': 'claude',
                    'model': None, 'adapter': 'x:y', 'cmd': [], 'cwd': str(self.root),
                    'prompt': prompt, 'live_permission': False, 'retry_of': retry_of,
                    'store_root': str(store_obj.root), 'usage_root': str(store_obj.root),
                    'profile_home': None}

        def launch(exe, script, path, store_obj, env=None, ready_timeout=10.0):
            data = json.loads(Path(path).read_text(encoding='utf-8'))
            launches.append((data, env))
            store_obj.write_state(dict(status=rt.RUNNING, attempt_id=data['attempt_id'],
                                       session_id='s1'))

        self.mock(api.engine, 'prepare_launch', side_effect=prepare)
        self.mock(api.engine, 'launch_detached_supervisor', side_effect=launch)
        before = dict(os.environ)
        with patch.dict(os.environ, {'PARENT_SECRET': 'top-secret-value'}):
            liteorche.approve('w', 'a1', 'a1', 'deny', env={'API_X': 'from-approve'})
        data, passed_env = launches[0]
        self.assertEqual(data['env'], {'OLD_X': 'old', 'API_X': 'from-approve'})
        self.assertEqual(passed_env, {'OLD_X': 'old', 'API_X': 'from-approve'})
        self.assertNotIn('PARENT_SECRET', json.dumps(data))
        self.assertEqual(dict(os.environ), before)

    def test_approval_flow_ask_approve_wait_reply(self):
        def dispatch(run_id, spec, prompt, row, save):
            store2 = rt.WorkerStore(None, run_id, 'w')
            store2.write_state(dict(status=rt.RETRY_WITH_APPROVAL, attempt_id='a',
                                    started_at='2000'))
            store2.append_event({'type': 'PERMISSION_DENIED', 'ts': '2001',
                                 'data': {'req_id': 'p',
                                          'request': {'tool_name': 'bash'}}})
            row['worker_id'] = 'w'
            return 'w'

        self.mock(api.engine, 'dispatch', side_effect=dispatch)
        with self.assertRaises(ApprovalRequiredError) as ctx:
            liteorche.ask('question?', provider='fake')
        exc = ctx.exception
        self.assertEqual((exc.code, exc.exit_code), ('waiting_for_approval', 1))
        pending = exc.result['pending']
        ids = {k: pending[k] for k in ('worker_id', 'attempt_id', 'request_id')}
        self.assertEqual(ids, {'worker_id': 'w', 'attempt_id': 'a', 'request_id': 'p'})
        self.assertIn('run_id', exc.result)

        def approve(store_obj, attempt, req, decision, sandbox=None, *, out=None):
            store_obj.write_state(dict(status=rt.COMPLETED, attempt_id=attempt,
                                       last_message='approved answer'))

        self.mock(api.engine, 'approve', side_effect=approve)
        approved = liteorche.approve(ids['worker_id'], ids['attempt_id'],
                                     ids['request_id'], 'allow')
        self.assertEqual(approved['status'], rt.COMPLETED)
        waited = liteorche.wait(ids['worker_id'])
        self.assertEqual(waited['status'], rt.COMPLETED)
        reply = liteorche.reply(ids['worker_id'])
        self.assertEqual(reply['reply'], 'approved answer')

    def test_wait_timeout_failure_and_unknown_errors(self):
        self.worker(rt.FAILED)
        with self.assertRaises(WorkerFailedError) as ctx:
            liteorche.wait('w')
        exc = ctx.exception
        self.assertIsInstance(exc, LiteOrcheError)
        self.assertEqual((exc.code, exc.exit_code), ('worker_failed', 1))
        self.assertEqual((exc.result['worker_id'], exc.result['attempt_id']), ('w', 'a'))

        store = self.worker(rt.RUNNING, worker_id='slow')
        lock = rt.acquire_lock(store.lock_path)
        self.addCleanup(lock.close)
        with self.assertRaises(ApiTimeoutError) as ctx:
            liteorche.wait('slow', timeout=0)
        exc = ctx.exception
        self.assertEqual((exc.code, exc.exit_code), ('timeout', 124))
        self.assertEqual(exc.result['worker_id'], 'slow')
        self.assertTrue(exc.result['timed_out'])

        with self.assertRaises(InvalidRequestError) as ctx:
            liteorche.inspect('nobody')
        self.assertEqual((ctx.exception.code, ctx.exception.exit_code),
                         ('invalid_request', 2))
        self.assertIsNone(ctx.exception.result)

    def test_partial_env_keeps_ambient_home_and_explicit_home_wins(self):
        self.worker(rt.COMPLETED, worker_id='w1', last_message='one')
        before = dict(os.environ)
        self.assertEqual(liteorche.inspect('w1', env={'API_X': '1'})['status'],
                         rt.COMPLETED)
        self.assertEqual(liteorche.reply('w1', env={'API_X': '1'})['reply'], 'one')

        home2 = self.root / 'home2'
        home2.mkdir()
        rt.WorkerStore(str(home2 / '.liteorche'), 'r2', 'w2').write_state(
            dict(status=rt.COMPLETED, attempt_id='b', last_message='two'))
        result = liteorche.inspect('w2', home=home2,
                                   env={'LITEORCHE_HOME': str(self.home)})
        self.assertEqual((result['worker_id'], result['status']),
                         ('w2', rt.COMPLETED))
        self.assertEqual(liteorche.inspect('w2', home=home2)['worker_id'], 'w2')
        self.assertEqual(dict(os.environ), before)
        self.assertNotIn('API_X', os.environ)

    def test_home_env_and_thread_safety_without_global_changes(self):
        home2 = self.root / 'userhome'
        home2.mkdir()
        rt.WorkerStore(None, 'r', 'w1', home=home2).write_state(
            dict(status=rt.COMPLETED, attempt_id='a', last_message='one'))
        env_root = self.root / 'envroot'
        env = {'LITEORCHE_HOME': 'ignored', 'LITEORCHE_HOME': str(env_root)}
        rt.WorkerStore(None, 'r', 'w2', env=env).write_state(
            dict(status=rt.COMPLETED, attempt_id='b', last_message='two'))
        rt.WorkerStore(None, 'r', 'w3').write_state(
            dict(status=rt.COMPLETED, attempt_id='c', last_message='three'))

        before_cwd = os.getcwd()
        before_env = dict(os.environ)
        self.assertEqual(liteorche.inspect('w1', home=home2)['status'], rt.COMPLETED)
        self.assertEqual(liteorche.reply('w2', env=env)['reply'], 'two')

        def work(worker_id):
            return (liteorche.inspect(worker_id)['worker_id'],
                    liteorche.wait(worker_id)['worker_id'],
                    liteorche.reply(worker_id)['worker_id'])

        with ThreadPoolExecutor(max_workers=3) as pool:
            results = list(pool.map(work, ['w3', 'w3', 'w3']))
        self.assertEqual(results, [('w3', 'w3', 'w3')] * 3)
        self.assertEqual(os.getcwd(), before_cwd)
        self.assertEqual(dict(os.environ), before_env)


class RunAndMergeApiTests(PythonApiTestBase):
    def test_run_plan_dict_resume_and_error_family(self):
        repo = self.root / 'repo'
        repo.mkdir()
        plan = {
            'cwd': str(repo),
            'steps': [
                {'step_id': 's1', 'title': 'One', 'provider': 'fake',
                 'brief': 'do one', 'allow': ['a.txt'], 'checkpoint': True},
                {'step_id': 's2', 'title': 'Two', 'provider': 'fake',
                 'brief': 'do two', 'allow': ['a.txt']},
            ],
        }
        state = self.root / 'state.json'

        def finish(self_run, step, row):
            row.update(status='DONE', changed=['a.txt'], verify_rc=0)
            self_run.save()

        with patch.object(orch.Run, 'run_step', finish):
            first = liteorche.run(plan, state, run_id='rapi')
            self.assertEqual((first['status'], first['finished']), ('checkpoint', False))
            second = liteorche.run(plan, state)
        self.assertEqual((second['run_id'], second['status'], second['finished']),
                         ('rapi', 'completed', True))

        state2 = self.root / 'state2.json'

        def fail(self_run, step, row):
            raise orch.RunError('step boom', code=7)

        with patch.object(orch.Run, 'run_step', fail):
            with self.assertRaises(LiteOrcheError) as ctx:
                liteorche.run(plan, state2, run_id='rfail')
        exc = ctx.exception
        self.assertEqual((exc.code, exc.exit_code, exc.message), ('run_error', 7, 'step boom'))
        self.assertEqual(exc.result['steps'][0]['error'], 'step boom')

        with self.assertRaises(InvalidRequestError) as ctx:
            liteorche.run({'cwd': str(repo), 'steps': []}, self.root / 'bad_state.json')
        self.assertEqual(ctx.exception.exit_code, 2)

    def test_run_parallel_plan_dict_and_dry_run(self):
        repo = self.repo()
        plan = {
            'cwd': str(repo),
            'steps': [{'step_id': 's1', 'title': 'One', 'provider': 'fake',
                       'brief': 'do', 'allow': ['a.txt']}],
        }
        state = self.root / 'pstate.json'
        result = liteorche.run_parallel(plan, state, run_id='rp', dry_run=True)
        self.assertEqual((result['run_id'], result['dry_run'], result['status']),
                         ('rp', True, 'dry_run'))
        self.assertEqual(result['steps'][0]['branch'], 'liteorche/rp/s1')
        self.assertFalse(state.exists())

    def test_merge_and_clean_errors_raise_family_with_partial_result(self):
        repo = self.repo()
        state, path = self.predicted(
            repo, {'s1': {'a.txt': 'left\n'}, 's2': {'a.txt': 'right\n'}}, 'run-conflict')
        # Make a real three-way conflict by editing a shared file with distinct hunks.
        (repo / 'a.txt').write_text('line1\nline2\nline3\n', encoding='utf-8')
        self.git(repo, 'add', 'a.txt')
        self.git(repo, 'commit', '-q', '-m', 'shared')
        repo2 = self.root / 'repo2'
        repo2.mkdir()
        self.git(repo2, 'init', '-q')
        self.git(repo2, 'config', 'user.email', 'test@example.invalid')
        self.git(repo2, 'config', 'user.name', 'Test')
        (repo2 / 'shared.txt').write_text('line1\nline2\nline3\n', encoding='utf-8')
        self.git(repo2, 'add', 'shared.txt')
        self.git(repo2, 'commit', '-q', '-m', 'base')
        _state, path2 = self.predicted(
            repo2, {'s1': {'shared.txt': 'line1\nLEFT\nline3\n'},
                    's2': {'shared.txt': 'line1\nRIGHT\nline3\n'}}, 'run-conflict2')
        with self.assertRaises(LiteOrcheError) as ctx:
            liteorche.merge(path2, approve=True)
        exc = ctx.exception
        self.assertEqual((exc.code, exc.exit_code), ('invalid_request', 2))
        self.assertTrue(exc.result['refusals'])
        files = [name for item in exc.result['conflicts'] for name in item['files']]
        self.assertIn('shared.txt', files)

        repo3 = self.root / 'repo3'
        repo3.mkdir()
        self.git(repo3, 'init', '-q')
        self.git(repo3, 'config', 'user.email', 'test@example.invalid')
        self.git(repo3, 'config', 'user.name', 'Test')
        (repo3 / 'a.txt').write_text('base\n', encoding='utf-8')
        self.git(repo3, 'add', 'a.txt')
        self.git(repo3, 'commit', '-q', '-m', 'base')
        _state3, path3 = self.predicted(repo3, {'s1': {'a.txt': 'changed\n'}}, 'run-clean')
        with self.assertRaises(LiteOrcheError) as ctx:
            liteorche.clean(path3, approve=True)
        exc = ctx.exception
        self.assertEqual((exc.code, exc.exit_code), ('invalid_request', 2))
        self.assertTrue(exc.result['refusals'])
        self.assertEqual(exc.result['cleaned_steps'], [])

    def test_merge_passes_home_to_core(self):
        repo = self.repo()
        _state, path = self.predicted(repo, {'s1': {'a.txt': 'one\n'}}, 'run-home')
        seen = {}

        def fake_merge(repo_root, state, *, approve=False, commit=False,
                       step_ids=None, save=None, home=None):
            seen['home'] = home
            return {'approved': approve, 'applied': False, 'drift': [], 'plan': [],
                    'has_conflicts': False}

        self.mock(wt, 'merge_worktrees', side_effect=fake_merge)
        liteorche.merge(path, home=self.root / 'userhome')
        self.assertEqual(seen['home'], self.root / 'userhome')

    def test_run_env_reaches_worker_and_verify_without_mutating_environ(self):
        repo = self.repo()
        plan = {
            'cwd': str(repo),
            'steps': [{'step_id': 's1', 'title': 'One', 'provider': 'fake',
                       'brief': 'do', 'allow': ['a.txt'],
                       'verify_cmd': ['py', '-c', 'pass'],
                       'env': {'STEP_Y': '2'}}],
        }
        dispatch_calls = []
        verify_calls = []

        def dispatch(run_id, spec, prompt, row, save, *args, **kwargs):
            dispatch_calls.append(kwargs)
            row['worker_id'] = 'w1'
            return 'w1'

        def verify(cmd, cwd, timeout=540, env=None):
            verify_calls.append(env)
            return 0, ''

        self.mock(api.engine, 'dispatch', side_effect=dispatch)
        self.mock(api.engine, 'run_verify', side_effect=verify)

        def fake_step(run, step, row):
            run.start_worker_phase(step, row, 'impl', step['step_id'], step['title'],
                                   step['provider'], step['brief'], 'impl')
            run.verify_step(step, row)
            row.update(status='DONE', changed=[], verify_rc=0)
            run.save()

        before = dict(os.environ)
        with patch.dict(os.environ, {'PARENT_SECRET': 'top-secret'}), \
             patch.object(orch.Run, 'run_step', fake_step):
            liteorche.run(plan, self.root / 'env_state.json', run_id='renv',
                          env={'API_X': '1'})
        for passed in (dispatch_calls[0]['env'], verify_calls[0]):
            self.assertEqual(passed, {'API_X': '1', 'STEP_Y': '2'})
            self.assertNotIn('PARENT_SECRET', passed)
            self.assertNotIn('LITEORCHE_HOME', passed)
        self.assertEqual(dict(os.environ), before)
        self.assertNotIn('API_X', os.environ)
        self.assertNotIn('PARENT_SECRET', os.environ)

    def test_run_parallel_env_reaches_setup_and_worker(self):
        repo = self.repo()
        out = self.root / 'setup-env.txt'
        script = ("import os, pathlib; "
                  "pathlib.Path(r'%s').write_text("
                  "str(os.environ.get('API_X')) + '|' + str(os.environ.get('STEP_Y')))" % out)
        plan = {
            'cwd': str(repo),
            'steps': [{'step_id': 's1', 'title': 'One', 'provider': 'fake',
                       'brief': 'do', 'allow': ['a.txt'],
                       'setup_cmd': [sys.executable, '-c', script],
                       'timeout': 30,
                       'env': {'STEP_Y': '2'}}],
        }
        dispatch_calls = []

        def dispatch(run_id, spec, prompt, row, save, *args, **kwargs):
            dispatch_calls.append(kwargs)
            row.update(worker_id='w1', status='DONE')
            save()
            return 'w1'

        def fake_execute(self_run, timeout=None, *, out=None, emit=None):
            wt_mod = orch._require_worktrees()
            step = self_run.steps[0]
            self_run._start_step(wt_mod, step, self_run.state['steps']['s1'])
            return 0

        self.mock(api.engine, 'dispatch', side_effect=dispatch)
        before = dict(os.environ)
        with patch.object(parallel_run.ParallelRun, 'execute', fake_execute):
            liteorche.run_parallel(plan, self.root / 'penv_state.json', run_id='rpenv',
                                   env={'API_X': '1'})
        self.assertEqual(out.read_text(encoding='utf-8'), '1|2')
        passed = dispatch_calls[0]['env']
        self.assertEqual(passed['API_X'], '1')
        self.assertEqual(passed['STEP_Y'], '2')
        self.assertIn('LITEORCHE_WORKTREE_DIR', passed)
        self.assertNotIn('LITEORCHE_HOME', passed)
        self.assertEqual(dict(os.environ), before)
        self.assertNotIn('API_X', os.environ)

    def test_run_and_run_parallel_raise_error_subclasses(self):
        repo = self.repo()
        plan = {
            'cwd': str(repo),
            'steps': [{'step_id': 's1', 'title': 'One', 'provider': 'fake',
                       'brief': 'do', 'allow': ['a.txt']}],
        }
        run_cases = [
            (orch.RunError('need approval', code=1, status='NEEDS_INPUT'),
             ApprovalRequiredError, 'waiting_for_approval', 1),
            (orch.RunError('timed out', code=124), ApiTimeoutError, 'timeout', 124),
            (orch.RunError('bad request', code=2), InvalidRequestError,
             'invalid_request', 2),
        ]
        for index, (error, expected, code, exit_code) in enumerate(run_cases):
            def fail(self_run, step, row, error=error):
                raise error
            with self.subTest(kind='run', code=code):
                with patch.object(orch.Run, 'run_step', fail):
                    with self.assertRaises(expected) as ctx:
                        liteorche.run(plan, self.root / ('err_%d.json' % index),
                                      run_id='rerr%d' % index)
                self.assertEqual((ctx.exception.code, ctx.exception.exit_code),
                                 (code, exit_code))
                self.assertIsNotNone(ctx.exception.result)

        parallel_cases = [
            (1, 'NEEDS_INPUT', ApprovalRequiredError, 'waiting_for_approval', 1),
            (124, 'FAILED', ApiTimeoutError, 'timeout', 124),
            (2, 'FAILED', InvalidRequestError, 'invalid_request', 2),
        ]
        for index, (rc, row_status, expected, code, exit_code) in enumerate(parallel_cases):
            def fake_execute(self_run, timeout=None, *, out=None, emit=None,
                             rc=rc, row_status=row_status):
                self_run.state['steps']['s1']['status'] = row_status
                self_run.save()
                return rc
            with self.subTest(kind='run_parallel', code=code):
                with patch.object(parallel_run.ParallelRun, 'execute', fake_execute):
                    with self.assertRaises(expected) as ctx:
                        liteorche.run_parallel(plan, self.root / ('perr_%d.json' % index),
                                               run_id='rperr%d' % index)
                self.assertEqual((ctx.exception.code, ctx.exception.exit_code),
                                 (code, exit_code))
                self.assertIsNotNone(ctx.exception.result)

    def test_merge_home_wins_over_ambient_env(self):
        repo = self.repo()
        _state, path = self.predicted(repo, {'s1': {'a.txt': 'one\n'}}, 'run-home-wins')
        home2 = self.root / 'userhome'
        home2.mkdir()
        locks = []
        original = wt.acquire_lock

        def spy(lock_path, *args, **kwargs):
            locks.append(Path(lock_path))
            return original(lock_path, *args, **kwargs)

        self.mock(wt, 'acquire_lock', side_effect=spy)
        liteorche.merge(path, approve=True, home=home2)
        self.assertTrue(any(str(p).startswith(str(home2 / '.liteorche'))
                            for p in locks), locks)

    def test_path_arguments_accept_str_and_path(self):
        repo = self.repo()
        plan = {
            'cwd': str(repo),
            'steps': [{'step_id': 's1', 'title': 'One', 'provider': 'fake',
                       'brief': 'do', 'allow': ['a.txt']}],
        }
        for state in (str(self.root / 'run_str.json'), self.root / 'run_path.json'):
            result = liteorche.run(plan, state, run_id='rpath', dry_run=True)
            self.assertEqual(result['state_path'], str(Path(state).resolve()))

        def fake_execute(self_run, timeout=None, *, out=None, emit=None):
            self_run.save()
            return 0

        with patch.object(parallel_run.ParallelRun, 'execute', fake_execute):
            for state in (str(self.root / 'par_str.json'), self.root / 'par_path.json'):
                result = liteorche.run_parallel(plan, state, run_id='ppath')
                self.assertEqual(result['state_path'], str(Path(state).resolve()))

        _state, path = self.predicted(repo, {'s1': {'a.txt': 'one\n'}}, 'run-path-state')
        merged = liteorche.merge(str(path))
        self.assertEqual(merged['state_path'], str(path.resolve()))
        cleaned = liteorche.clean(str(path))
        self.assertEqual(cleaned['state_path'], str(path.resolve()))

    def test_clean_and_merge_accept_env_for_worker_state(self):
        repo = self.repo()
        alt = self.root / 'alt-state'
        _state, path = self.predicted(repo, {'s1': {'a.txt': 'one\n'}}, 'run-merge-env')
        locks = []
        original = wt.acquire_lock

        def spy(lock_path, *args, **kwargs):
            locks.append(Path(lock_path))
            return original(lock_path, *args, **kwargs)

        self.mock(wt, 'acquire_lock', side_effect=spy)
        liteorche.merge(path, approve=True, env={'LITEORCHE_HOME': str(alt)})
        self.assertTrue(any(str(p).startswith(str(alt)) for p in locks), locks)

    def test_clean_env_finds_worker_state_outside_home(self):
        repo = self.repo()
        alt = self.root / 'alt-state'
        state, path = self.predicted(repo, {'s1': {'a.txt': 'two\n'}}, 'run-clean-env')
        state['steps']['s1'].update(worker_id='w1', agent_id='w1', attempt_id='a1')
        path.write_text(json.dumps(state), encoding='utf-8')
        rt.WorkerStore(str(alt), 'run-clean-env', 'w1').write_state(
            dict(status=rt.COMPLETED, attempt_id='a1'))
        result = liteorche.clean(path, approve=True, force=True,
                                 env={'LITEORCHE_HOME': str(alt)})
        self.assertTrue(result['cleaned'])
        self.assertEqual(result['cleaned_steps'], ['s1'])

    def test_no_printing_or_sys_exit(self):
        self.worker(rt.COMPLETED, last_message='ok')
        repo = self.repo()
        _state, path = self.predicted(repo, {'s1': {}}, 'run-quiet')
        out, err = StringIO(), StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            liteorche.inspect('w')
            liteorche.wait('w')
            liteorche.reply('w')
            liteorche.run({'cwd': str(repo), 'steps': [
                {'step_id': 's1', 'title': 'T', 'provider': 'fake', 'brief': 'b',
                 'allow': []}]}, self.root / 'quiet_state.json', dry_run=True)
            liteorche.merge(path)
            liteorche.clean(path)
        self.assertEqual((out.getvalue(), err.getvalue()), ('', ''))


class ApproveProfileLookupTests(PythonApiTestBase):
    """Approve retries must resolve profiles with the same home/env as the state."""

    def make_home(self, name, model):
        root = self.root / name
        lite = root / '.liteorche'
        lite.mkdir(parents=True)
        (lite / 'profiles.json').write_text(json.dumps({'profiles': {
            'claude': {'provider': 'claude', 'model': model}}}), encoding='utf-8')
        return root, lite

    def setUp(self):
        super().setUp()
        (self.home / 'profiles.json').write_text(json.dumps({'profiles': {
            'claude': {'provider': 'claude', 'model': 'ambient'}}}), encoding='utf-8')
        self.explicit_home, self.explicit_lite = self.make_home('explicit-user', 'explicit')
        self.env_home, self.env_lite = self.make_home('env-user', 'env-model')
        self.saved_home, self.saved_lite = self.make_home('saved-user', 'saved-model')
        self.captured = []
        self.launches = []

        def prepare(store_obj, attempt, prompt, spec, session=None, retry_of=None,
                    sandbox=None, *, profile=None, profile_home=None, home=None, env=None):
            self.captured.append({'profile': profile, 'profile_home': profile_home,
                                  'home': home, 'env': env})
            return {'run_id': store_obj.run_id, 'worker_id': store_obj.worker_id,
                    'attempt_id': attempt, 'spec': dict(spec, read_only=False),
                    'provider_name': profile['provider'], 'model': profile.get('model'),
                    'adapter': 'x:y', 'cmd': [], 'cwd': str(spec.get('cwd') or self.root),
                    'prompt': prompt, 'live_permission': False, 'retry_of': retry_of,
                    'store_root': str(store_obj.root), 'usage_root': str(store_obj.root),
                    'profile_home': profile_home}

        def launch(exe, script, path, store_obj, env=None, ready_timeout=10.0):
            data = json.loads(Path(path).read_text(encoding='utf-8'))
            self.launches.append((data, env))
            store_obj.write_state(dict(status=rt.RUNNING, attempt_id=data['attempt_id'],
                                       session_id='s1'))

        self.mock(rt, 'prepare_launch', side_effect=prepare)
        self.mock(api.engine, 'launch_detached_supervisor', side_effect=launch)

    def retry_worker(self, name, state_lite, model, profile_home=None):
        run_id = 'r-' + name
        worker_id = 'w-' + name
        store = rt.WorkerStore(str(state_lite), run_id, worker_id)
        store.write_state(dict(status=rt.RETRY_WITH_APPROVAL, attempt_id='a1',
                               session_id='s1', read_only=False))
        launch = {'run_id': run_id, 'worker_id': worker_id, 'attempt_id': 'a1',
                  'provider_name': 'claude', 'model': model, 'live_permission': False,
                  'spec': {'provider': 'claude', 'cwd': str(self.root), 'read_only': False},
                  'profile_home': profile_home}
        (store.worker_dir / 'launch-a1.json').write_text(json.dumps(launch), encoding='utf-8')
        return worker_id

    def test_explicit_home_and_env_choose_the_profile_home(self):
        cases = [
            ('explicit', self.explicit_lite, 'explicit', 'explicit',
             {'home': self.explicit_home}, str(self.explicit_lite)),
            ('env', self.env_lite, 'env-model', None,
             {'env': {'LITEORCHE_HOME': str(self.env_lite)}}, str(self.env_lite)),
            ('saved-over-env', self.env_lite, 'saved-model', str(self.saved_lite),
             {'env': {'LITEORCHE_HOME': str(self.env_lite)}}, str(self.saved_lite)),
            ('home-over-saved', self.explicit_lite, 'explicit', str(self.saved_lite),
             {'home': self.explicit_home}, str(self.explicit_lite)),
        ]
        before = dict(os.environ)
        with patch.dict(os.environ, {'PARENT_SECRET': 'top-secret-value'}):
            for name, state_lite, model, saved, kwargs, expected_home in cases:
                with self.subTest(case=name):
                    self.captured.clear()
                    self.launches.clear()
                    worker = self.retry_worker(name, state_lite, model, saved)
                    liteorche.approve(worker, 'a1', 'a1', 'deny', **kwargs)
                    self.assertEqual(self.captured[-1]['profile_home'], expected_home)
                    self.assertEqual(self.captured[-1]['profile']['model'], model)
                    self.assertEqual(self.launches[-1][0]['profile_home'], expected_home)
                    self.assertNotIn('PARENT_SECRET', json.dumps(self.launches[-1][0]))
        self.assertEqual(dict(os.environ), before)


class LaunchRecordPersistenceTests(PythonApiTestBase):
    """Launch files must store only caller-provided env values, never parent env."""

    def setUp(self):
        super().setUp()
        self.launches = []

        def prepare(store, attempt, prompt, spec, session=None, retry_of=None,
                    sandbox=None, **kwargs):
            return {'run_id': store.run_id, 'worker_id': store.worker_id,
                    'attempt_id': attempt,
                    'spec': dict(spec, read_only=bool(spec.get('read_only', False))),
                    'provider_name': spec.get('provider', 'fake'), 'model': None,
                    'adapter': 'x:y', 'cmd': [],
                    'cwd': str(spec.get('cwd') or self.root), 'prompt': prompt,
                    'live_permission': False, 'retry_of': retry_of, 'store_root': str(store.root),
                    'usage_root': str(store.root), 'profile_home': None}

        def launch(exe, script, path, store, env=None, ready_timeout=10.0):
            data = json.loads(Path(path).read_text(encoding='utf-8'))
            self.launches.append((Path(path), data, env))
            spec = data.get('spec') or {}
            sid = spec.get('step_id') or 's1'
            reply = ('answer' if spec.get('cmd') == 'ask'
                     else f"ID: {sid}\nStatus: done\nVerification: pass")
            store.write_state(dict(status=rt.COMPLETED, attempt_id=data['attempt_id'],
                                   last_message=reply))

        self.mock(api.engine, 'prepare_launch', side_effect=prepare)
        self.mock(api.engine, 'launch_detached_supervisor', side_effect=launch)

    def assert_launch_clean(self, data, expected_env):
        text = json.dumps(data)
        self.assertNotIn('PARENT_SECRET', text)
        self.assertNotIn('top-secret-value', text)
        self.assertEqual(data.get('env'), expected_env)

    def test_ask_launch_record_env_api_and_cli(self):
        with patch.dict(os.environ, {'PARENT_SECRET': 'top-secret-value'}):
            self.launches.clear()
            liteorche.ask('q', provider='fake', run_id='rask0', cwd=self.root)
            self.assert_launch_clean(self.launches[-1][1], None)

            self.launches.clear()
            liteorche.ask('q', provider='fake', run_id='rask1', cwd=self.root,
                          env={'API_X': '1'})
            self.assert_launch_clean(self.launches[-1][1], {'API_X': '1'})

            self.launches.clear()
            code, out, err = self.capture(
                cli.main, ['ask', '--run-id', 'rask2', '--provider', 'fake',
                           '--cwd', str(self.root), '--question', 'q'])
            self.assertEqual(code, 0, err)
            self.assert_launch_clean(self.launches[-1][1], None)

    def test_run_launch_record_env_api_and_cli(self):
        repo = self.repo()
        plan = {
            'cwd': str(repo),
            'steps': [{'step_id': 's1', 'title': 'One', 'provider': 'fake',
                       'brief': 'do', 'allow': [], 'env': {'STEP_Y': '2'}}],
        }
        plan_path = self.root / 'launch_plan.json'
        plan_path.write_text(json.dumps(plan), encoding='utf-8')
        with patch.dict(os.environ, {'PARENT_SECRET': 'top-secret-value'}):
            self.launches.clear()
            liteorche.run(plan, self.root / 'lrun0.json', run_id='rrun0')
            self.assert_launch_clean(self.launches[-1][1], {'STEP_Y': '2'})

            self.launches.clear()
            liteorche.run(plan, self.root / 'lrun1.json', run_id='rrun1',
                          env={'API_X': '1'})
            self.assert_launch_clean(self.launches[-1][1],
                                     {'API_X': '1', 'STEP_Y': '2'})

            self.launches.clear()
            code, out, err = self.capture(
                cli.main, ['run', '--plan', str(plan_path), '--state',
                           str(self.root / 'lrun2.json'), '--run-id', 'rrun2'])
            self.assertEqual(code, 0, err)
            self.assert_launch_clean(self.launches[-1][1], {'STEP_Y': '2'})

    def test_run_parallel_launch_record_env_api_and_cli(self):
        repo = self.repo()
        plan = {
            'cwd': str(repo),
            'steps': [{'step_id': 's1', 'title': 'One', 'provider': 'fake',
                       'brief': 'do', 'allow': [], 'env': {'STEP_Y': '2'}}],
        }
        plan_path = self.root / 'launch_par_plan.json'
        plan_path.write_text(json.dumps(plan), encoding='utf-8')
        base_keys = {'STEP_Y', 'LITEORCHE_WORKTREE_DIR', 'LITEORCHE_WORKTREE_BRANCH',
                     'LITEORCHE_BASE_SHA', 'LITEORCHE_STEP_ID'}

        def check(data, expected_keys):
            text = json.dumps(data)
            self.assertNotIn('PARENT_SECRET', text)
            self.assertNotIn('top-secret-value', text)
            self.assertEqual(set(data.get('env') or {}), expected_keys)
            self.assertEqual(data['env']['STEP_Y'], '2')
            self.assertEqual(data['env']['LITEORCHE_STEP_ID'], 's1')

        with patch.dict(os.environ, {'PARENT_SECRET': 'top-secret-value'}):
            self.launches.clear()
            liteorche.run_parallel(plan, self.root / 'lpar0.json', run_id='rpar0')
            check(self.launches[-1][1], base_keys)

            self.launches.clear()
            liteorche.run_parallel(plan, self.root / 'lpar1.json', run_id='rpar1',
                                   env={'API_X': '1'})
            check(self.launches[-1][1], base_keys | {'API_X'})
            self.assertEqual(self.launches[-1][1]['env']['API_X'], '1')

            self.launches.clear()
            code, out, err = self.capture(
                cli.main, ['run-parallel', '--plan', str(plan_path), '--state',
                           str(self.root / 'lpar2.json'), '--run-id', 'rpar2'])
            self.assertEqual(code, 0, err)
            check(self.launches[-1][1], base_keys)

    def retry_worker(self, run_id, previous_env=None):
        worker_id = 'w-' + run_id
        store = rt.WorkerStore(None, run_id, worker_id)
        store.write_state(dict(status=rt.RETRY_WITH_APPROVAL, attempt_id='a1',
                               session_id='s1', read_only=False))
        launch = {'run_id': run_id, 'worker_id': worker_id, 'attempt_id': 'a1',
                  'provider_name': 'claude', 'live_permission': False,
                  'spec': {'provider': 'claude', 'cwd': str(self.root),
                           'read_only': False},
                  'profile_home': None}
        if previous_env is not None:
            launch['env'] = previous_env
        (store.worker_dir / 'launch-a1.json').write_text(json.dumps(launch),
                                                        encoding='utf-8')
        return worker_id

    def test_approve_retry_launch_record_env_api_and_cli(self):
        cases = [
            ('api-none', None, None, None),
            ('api-env', None, {'API_X': '1'}, {'API_X': '1'}),
            ('api-prev', {'OLD_X': 'old'}, None, {'OLD_X': 'old'}),
            ('api-both', {'OLD_X': 'old'}, {'API_X': '1'},
             {'OLD_X': 'old', 'API_X': '1'}),
        ]
        with patch.dict(os.environ, {'PARENT_SECRET': 'top-secret-value'}):
            for run_id, previous, env, expected in cases:
                with self.subTest(case=run_id):
                    self.launches.clear()
                    worker_id = self.retry_worker(run_id, previous)
                    kwargs = {'env': env} if env is not None else {}
                    liteorche.approve(worker_id, 'a1', 'a1', 'deny', **kwargs)
                    self.assert_launch_clean(self.launches[-1][1], expected)

            for run_id, previous, expected in (
                    ('cli-none', None, None),
                    ('cli-prev', {'OLD_X': 'old'}, {'OLD_X': 'old'})):
                with self.subTest(case=run_id):
                    self.launches.clear()
                    worker_id = self.retry_worker(run_id, previous)
                    code, out, err = self.capture(
                        cli.main, ['approve', worker_id, '--attempt-id', 'a1',
                                   '--request-id', 'a1', '--decision', 'deny'])
                    self.assertEqual(code, 0, err)
                    self.assert_launch_clean(self.launches[-1][1], expected)


    def test_dispatch_reuse_merges_new_env_over_saved(self):
        cases = [
            ('reuse-none', None, {'TOKEN': 'new'}, {'TOKEN': 'new'}),
            ('reuse-replace', {'TOKEN': 'old'}, {'TOKEN': 'new'}, {'TOKEN': 'new'}),
            ('reuse-merge', {'OLD_X': 'old'}, {'TOKEN': 'new'},
             {'OLD_X': 'old', 'TOKEN': 'new'}),
        ]
        with patch.dict(os.environ, {'PARENT_SECRET': 'top-secret-value'}):
            for run_id, previous_env, new_env, expected in cases:
                with self.subTest(case=run_id):
                    self.launches.clear()
                    worker_id = 'w-' + run_id
                    store = rt.WorkerStore(None, run_id, worker_id)
                    store.write_state(dict(status=rt.COMPLETED, attempt_id='a1',
                                           session_id='s1'))
                    launch = {'run_id': run_id, 'worker_id': worker_id,
                              'attempt_id': 'a1', 'provider_name': 'fake',
                              'model': None, 'live_permission': False,
                              'spec': {'provider': 'fake', 'cwd': str(self.root),
                                       'read_only': False},
                              'profile_home': None}
                    if previous_env is not None:
                        launch['env'] = previous_env
                    (store.worker_dir / 'launch-a1.json').write_text(
                        json.dumps(launch), encoding='utf-8')
                    api.engine.dispatch(run_id, {'provider': 'fake'}, 'prompt', {},
                                        lambda: None, reuse=worker_id, env=new_env)
                    self.assert_launch_clean(self.launches[-1][1], expected)


class FinalReviewRegressionTests(PythonApiTestBase):
    def test_ask_empty_run_id_is_invalid_before_launch(self):
        with self.assertRaises(InvalidRequestError) as ctx:
            liteorche.ask('q', provider='fake', run_id='')
        self.assertEqual((ctx.exception.code, ctx.exception.exit_code),
                         ('invalid_request', 2))
        self.assertIn('Invalid identifier', ctx.exception.message)

    def test_env_home_userprofile_and_tilde_are_isolated(self):
        parent_home = self.root / 'parent-home'
        parent_home.mkdir()
        iso = self.root / 'isolated'
        rt.WorkerStore(str(iso / '.liteorche'), 'r', 'w-home').write_state(
            dict(status=rt.COMPLETED, attempt_id='a', last_message='isolated-home'))
        iso_sub = iso / 'sub'
        rt.WorkerStore(str(iso_sub), 'r', 'w-tilde').write_state(
            dict(status=rt.COMPLETED, attempt_id='a', last_message='isolated-tilde'))
        iso_profile = self.root / 'isolated-profile'
        rt.WorkerStore(str(iso_profile / '.liteorche'), 'r', 'w-userprofile').write_state(
            dict(status=rt.COMPLETED, attempt_id='a', last_message='isolated-profile'))
        with patch.dict(os.environ, {'HOME': str(parent_home)}, clear=True):
            self.assertEqual(liteorche.reply('w-home', env={'HOME': str(iso)})['reply'],
                             'isolated-home')
            self.assertEqual(
                liteorche.reply('w-tilde', env={'LITEORCHE_HOME': '~/sub',
                                                'HOME': str(iso)})['reply'],
                'isolated-tilde')
            self.assertEqual(
                liteorche.reply('w-userprofile',
                                env={'USERPROFILE': str(iso_profile)})['reply'],
                'isolated-profile')

    def test_case_insensitive_liteorche_home_lookup(self):
        alt = self.root / 'alt-home'
        rt.WorkerStore(str(alt), 'r', 'w').write_state(
            dict(status=rt.COMPLETED, attempt_id='a', last_message='from-alt'))
        rt.WorkerStore(None, 'r', 'w').write_state(
            dict(status=rt.COMPLETED, attempt_id='a', last_message='from-ambient'))
        if os.name != 'nt':  # Names are case-sensitive here: not LITEORCHE_HOME.
            self.assertEqual(
                liteorche.reply('w', env={'liteorche_home': str(alt)})['reply'],
                'from-ambient')
            return
        self.assertEqual(liteorche.reply('w', env={'liteorche_home': str(alt)})['reply'],
                         'from-alt')
        self.assertEqual(rt.runtime_root(env={'liteorche_home': str(alt)}), alt)
        repo = self.repo()
        plan = {'cwd': str(repo), 'steps': [
            {'step_id': 's1', 'title': 'T', 'provider': 'fake', 'brief': 'b', 'allow': []}]}
        run = parallel_run.ParallelRun(plan, self.root / 'pstate.json', 'rlow',
                                       env={'liteorche_home': str(alt)})
        self.assertEqual(run.worktree_root, (alt / 'worktrees').resolve())

    def test_explicit_home_is_the_liteorche_home_for_children(self):
        repo = self.repo()
        plan = {'cwd': str(repo), 'steps': [
            {'step_id': 's1', 'title': 'One', 'provider': 'fake', 'brief': 'do',
             'allow': ['a.txt'], 'verify_cmd': ['py', '-c', 'pass'],
             'env': {'STEP_Y': '2'}}]}
        home2 = self.root / 'explicit-home'
        home2.mkdir()
        dispatch_calls, verify_calls = [], []

        def dispatch(run_id, spec, prompt, row, save, *args, **kwargs):
            dispatch_calls.append(kwargs)
            row['worker_id'] = 'w1'
            return 'w1'

        def verify(cmd, cwd, timeout=540, env=None):
            verify_calls.append(env)
            return 0, ''

        self.mock(api.engine, 'dispatch', side_effect=dispatch)
        self.mock(api.engine, 'run_verify', side_effect=verify)

        def fake_step(run, step, row):
            run.start_worker_phase(step, row, 'impl', step['step_id'], step['title'],
                                   step['provider'], step['brief'], 'impl')
            run.verify_step(step, row)
            row.update(status='DONE', changed=[], verify_rc=0)
            run.save()

        with patch.object(orch.Run, 'run_step', fake_step):
            liteorche.run(plan, self.root / 'home_state.json', run_id='rhome',
                          home=home2)
        expected = str(home2 / '.liteorche')
        for passed in (dispatch_calls[0]['env'], verify_calls[0]):
            self.assertEqual(passed['LITEORCHE_HOME'], expected)
            self.assertNotEqual(passed['LITEORCHE_HOME'], os.environ['LITEORCHE_HOME'])

    def test_provider_path_overlay_matches_parent_and_supervisor(self):
        old_bin = self.root / 'old-bin'
        new_bin = self.root / 'new-bin'
        old_bin.mkdir()
        new_bin.mkdir()
        name = 'claude.exe' if os.name == 'nt' else 'claude'
        for folder in (old_bin, new_bin):
            exe = folder / name
            exe.write_text('#!/bin/sh\nexit 0\n', encoding='utf-8')
            exe.chmod(0o755)
        launches = []

        def launch(exe, script, path, store, env=None, ready_timeout=10.0):
            data = json.loads(Path(path).read_text(encoding='utf-8'))
            launches.append((data, env))
            store.write_state(dict(status=rt.COMPLETED, attempt_id=data['attempt_id'],
                                   last_message='answer'))

        self.mock(api.engine, 'launch_detached_supervisor', side_effect=launch)
        old_path = str(old_bin) + os.pathsep + os.environ.get('PATH', '')
        with patch.dict(os.environ, {'PATH': old_path}):
            result = liteorche.ask('q', provider='claude', run_id='rpath',
                                   cwd=self.root, env={'PATH': str(new_bin)})
        self.assertEqual(result['reply'], 'answer')
        data, passed = launches[0]
        expected = os.path.normcase(str(new_bin / name))  # PATHEXT gives .EXE
        self.assertEqual(os.path.normcase(data['cmd'][0]), expected)
        self.assertEqual(data['env']['PATH'], str(new_bin))
        self.assertEqual(passed['PATH'], str(new_bin))
        from liteorche import supervisor
        config = self.root / 'launch.json'
        config.write_text(json.dumps(data), encoding='utf-8')
        with patch.dict(os.environ, {'PATH': str(new_bin), 'LITEORCHE_HOME': str(self.home)}), \
             patch.object(supervisor, 'run_supervisor', return_value={'status': rt.COMPLETED}) as run:
            self.assertEqual(supervisor.main([str(config)]), 0)
            run.assert_called_once()

    def test_merge_and_clean_validate_step_ids_and_booleans(self):
        repo = self.repo()
        state, path = self.predicted(repo, {
            'a': {'a.txt': 'a\n'}, 'b': {'a.txt': 'b\n'}, 'ab': {'a.txt': 'ab\n'}},
            'run-validate')
        merged = liteorche.merge(path, step_ids='ab')
        self.assertEqual([w['step_id'] for w in merged['worktrees']], ['ab'])
        cleaned = liteorche.clean(path, step_ids='ab')
        self.assertEqual([w['step_id'] for w in cleaned['worktrees']], ['ab'])
        for call in (lambda: liteorche.merge(path, approve='false'),
                     lambda: liteorche.clean(path, approve='false'),
                     lambda: liteorche.clean(path, approve=True, force='false'),
                     lambda: liteorche.merge(path, step_ids=[1]),
                     lambda: liteorche.clean(path, step_ids=123)):
            with self.subTest(call=call):
                with self.assertRaises(InvalidRequestError) as ctx:
                    call()
                self.assertEqual((ctx.exception.code, ctx.exception.exit_code),
                                 ('invalid_request', 2))
        self.assertTrue(all(Path(info['path']).exists() for info in state['worktrees']))

    def test_worker_launch_env_secrets_redacted_in_api_and_cli_output(self):
        secret = 'super-secret-token'
        store = rt.WorkerStore(None, 'r', 'w')
        store.write_state(dict(status=rt.WAITING_PERMISSION, attempt_id='a',
                               permission_request_id='p', last_message='reply ' + secret))
        store.write_permission_request('p', {'tool_name': 'bash',
                                             'tool_input': {'cmd': 'echo ' + secret}})
        lock = rt.acquire_lock(store.lock_path)
        self.addCleanup(lock.close)
        launch = {'run_id': 'r', 'worker_id': 'w', 'attempt_id': 'a',
                  'provider_name': 'fake', 'spec': {}, 'cmd': [],
                  'env': {'API_TOKEN': secret}}
        (store.worker_dir / 'launch-a.json').write_text(json.dumps(launch), encoding='utf-8')
        inspected = liteorche.inspect('w')
        self.assertNotIn(secret, json.dumps(inspected))
        self.assertIn('[REDACTED]', json.dumps(inspected))
        replied = liteorche.reply('w')
        self.assertNotIn(secret, json.dumps(replied))
        self.assertIn('[REDACTED]', replied['reply'])
        for argv in (['inspect', 'w', '--json'], ['wait', 'w', '--json', '--timeout', '0'],
                     ['reply', 'w', '--json']):
            out, err = StringIO(), StringIO()
            with redirect_stdout(out), redirect_stderr(err):
                cli.main(argv)
            self.assertNotIn(secret, out.getvalue() + err.getvalue())


class BoundaryHelpers(PythonApiTestBase):
    SECRET = 'zq9-boundary-secret-value'

    def fake_cli(self, folder):
        folder = self.root / folder
        folder.mkdir()
        exe = folder / ('claude.exe' if os.name == 'nt' else 'claude')
        exe.write_text('#!/bin/sh\nexit 0\n', encoding='utf-8')
        exe.chmod(0o755)
        return folder, exe

    def retry_worker(self, env=None, data=None):
        store = rt.WorkerStore(None, 'r', 'w')
        store.write_state(dict(status=rt.RETRY_WITH_APPROVAL, attempt_id='a1',
                               session_id='s1', read_only=False))
        launch = {'run_id': 'r', 'worker_id': 'w', 'attempt_id': 'a1',
                  'provider_name': 'claude', 'live_permission': False,
                  'spec': {'provider': 'claude', 'cwd': str(self.root), 'read_only': False},
                  'profile_home': None}
        if env is not None:
            launch['env'] = env
        (store.worker_dir / 'launch-a1.json').write_text(json.dumps(launch), encoding='utf-8')
        if data is not None:
            store.append_event({'type': 'PERMISSION_DENIED', 'ts': '9999',
                                'data': {'req_id': 'p1', 'request': data}})
        return store

    def launcher(self, status=rt.RUNNING):
        launches = []

        def launch(exe, script, path, store, env=None, ready_timeout=10.0):
            data = json.loads(Path(path).read_text(encoding='utf-8'))
            launches.append((data, env))
            store.write_state(dict(status=status, attempt_id=data['attempt_id'],
                                   session_id='s1', last_message='answer'))

        self.mock(api.engine, 'launch_detached_supervisor', side_effect=launch)
        return launches

    def plan(self, repo, **step):
        return {'cwd': str(repo), 'steps': [dict(
            {'step_id': 'add-tests', 'title': 'T', 'provider': 'fake', 'brief': 'b',
             'allow': []}, **step)]}

    def fake_prepare(self):
        def prepare(store, attempt, prompt, spec, session=None, retry_of=None,
                    sandbox=None, **kwargs):
            return {'run_id': store.run_id, 'worker_id': store.worker_id,
                    'attempt_id': attempt, 'spec': dict(spec, read_only=False),
                    'provider_name': 'fake', 'cmd': [], 'cwd': str(self.root)}

        self.mock(api.engine, 'prepare_launch', side_effect=prepare)


class BoundaryAndRetryRegressionTests(BoundaryHelpers):
    def test_approve_without_env_looks_up_the_saved_path(self):
        old_bin, _ = self.fake_cli('old-bin')
        new_bin, exe = self.fake_cli('new-bin')
        self.retry_worker(env={'PATH': str(new_bin)})
        launches = self.launcher()
        with patch.dict(os.environ, {'PATH': str(old_bin)}):
            liteorche.approve('w', 'a1', 'a1', 'deny')
        data, passed = launches[0]
        self.assertEqual(os.path.normcase(data['cmd'][0]), os.path.normcase(str(exe)))
        self.assertEqual(passed, {'PATH': str(new_bin)})

    def test_failed_restart_can_be_approved_again(self):
        bin_dir, _ = self.fake_cli('bin')
        store = self.retry_worker(env={'PATH': str(bin_dir)})
        receipt = store.control_dir / 'retry-a1'
        dead = patch.object(api.engine, 'launch_detached_supervisor')
        with dead:
            with self.assertRaises(LiteOrcheError):
                liteorche.approve('w', 'a1', 'a1', 'deny')
        self.assertFalse(receipt.exists())
        self.launcher()
        liteorche.approve('w', 'a1', 'a1', 'deny')
        self.assertTrue(receipt.exists())

    def test_uncertain_restart_is_not_replayed(self):
        bin_dir, _ = self.fake_cli('bin')
        store = self.retry_worker(env={'PATH': str(bin_dir)})
        with patch.object(api.engine, 'launch_detached_supervisor', side_effect=TimeoutError):
            with self.assertRaises(LiteOrcheError):
                liteorche.approve('w', 'a1', 'a1', 'deny')
        self.assertTrue((store.control_dir / 'retry-a1').exists())

    def test_redacted_requests_are_never_auto_approved(self):
        bin_dir, _ = self.fake_cli('bin')
        request = {'tool_name': 'Read', 'tool_input': {'file': '[REDACTED]'}}
        self.retry_worker(env={'PATH': str(bin_dir)}, data=request)
        locks = []

        def launch(exe, script, path, store, env=None, ready_timeout=10.0):
            attempt = json.loads(Path(path).read_text(encoding='utf-8'))['attempt_id']
            store.write_state(dict(status=rt.WAITING_PERMISSION, attempt_id=attempt,
                                   permission_request_id='p2'))
            store.write_permission_request('p2', request)
            locks.append(rt.acquire_lock(store.lock_path))

        self.mock(api.engine, 'launch_detached_supervisor', side_effect=launch)
        liteorche.approve('w', 'a1', 'p1', 'allow')
        for lock in locks:
            lock.close()
        self.assertEqual(list(rt.WorkerStore(None, 'r', 'w').control_dir.glob('*/*.res.json')), [])

    def test_approve_auto_grant_waits_before_immediate_wait_and_run(self):
        request_data = {'tool_name': 'Read', 'tool_input': {'file': 'a.txt'}}
        reply = 'ID: add-tests\nStatus: done\nVerification: pass'

        def prepare(store, attempt, prompt, spec, session=None, retry_of=None,
                    sandbox=None, **kwargs):
            return {'run_id': store.run_id, 'worker_id': store.worker_id,
                    'attempt_id': attempt, 'spec': dict(spec, read_only=False),
                    'provider_name': 'claude', 'model': None, 'adapter': 'x:y',
                    'cmd': [], 'cwd': str(self.root), 'prompt': prompt,
                    'live_permission': False, 'retry_of': retry_of,
                    'store_root': str(store.root), 'usage_root': str(store.root),
                    'profile_home': None}

        self.mock(api.engine, 'prepare_launch', side_effect=prepare)
        threads = []

        def auto_grant(store, attempt):
            started = threading.Event()

            def run_supervisor():
                lock = rt.acquire_lock(store.lock_path)
                try:
                    store.write_state(dict(status=rt.WAITING_PERMISSION,
                                           attempt_id=attempt,
                                           permission_request_id='p2'))
                    store.write_permission_request('p2', request_data)
                    started.set()
                    deadline = time.monotonic() + 5
                    while time.monotonic() < deadline:
                        if store.consume_permission_response('p2') is not None:
                            store.write_state(dict(status=rt.COMPLETED,
                                                   attempt_id=attempt,
                                                   last_message=reply))
                            return
                        time.sleep(.01)
                finally:
                    started.set()
                    lock.close()

            thread = threading.Thread(target=run_supervisor, daemon=True)
            threads.append(thread)
            thread.start()
            started.wait(timeout=5)

        def launch(exe, script, path, store, env=None, ready_timeout=10.0):
            data = json.loads(Path(path).read_text(encoding='utf-8'))
            attempt = data['attempt_id']
            if data.get('retry_of'):
                auto_grant(store, attempt)
            else:
                store.write_state(dict(status=rt.RETRY_WITH_APPROVAL,
                                       attempt_id=attempt, session_id='s1',
                                       read_only=False))
                store.append_event({'type': 'PERMISSION_DENIED', 'ts': '9999',
                                    'data': {'req_id': 'p1', 'request': request_data}})

        self.mock(api.engine, 'launch_detached_supervisor', side_effect=launch)

        self.retry_worker(data=request_data)
        liteorche.approve('w', 'a1', 'p1', 'allow')
        waited = liteorche.wait('w')
        self.assertEqual(waited['status'], rt.COMPLETED)

        repo = self.repo()
        plan = self.plan(repo)
        state = self.root / 'auto_grant_state.json'
        with self.assertRaises(ApprovalRequiredError) as ctx:
            liteorche.run(plan, state, run_id='r2')
        step = ctx.exception.result['steps'][0]
        pending = step['pending']
        liteorche.approve(step['worker_id'], pending['attempt_id'],
                          pending['request_id'], 'allow')
        result = liteorche.run(plan, state, run_id='r2')
        self.assertEqual(result['status'], 'completed')
        for thread in threads:
            thread.join(timeout=5)
            self.assertFalse(thread.is_alive())

    def test_retry_updates_every_phase_attempt_id(self):
        store = self.retry_worker()
        store.write_state(dict(status=rt.STARTING, attempt_id='a2'))
        store.write_state(dict(status=rt.COMPLETED, attempt_id='a2'))
        (store.worker_dir / 'launch-a2.json').write_text(
            json.dumps({'retry_of': 'a1'}), encoding='utf-8')
        row = {'attempt_id': 'a1', 'impl_attempt_id': 'a1', 'review_attempt_id': 'other'}
        orch.current(store, row)
        self.assertEqual((row['attempt_id'], row['impl_attempt_id'], row['review_attempt_id']),
                         ('a2', 'a2', 'other'))

    def test_merge_rejects_non_boolean_commit(self):
        _, path = self.predicted(self.repo(), {'a': {'a.txt': 'a\n'}})
        with self.assertRaises(InvalidRequestError):
            liteorche.merge(path, approve=True, commit='false')

    @unittest.skipIf(os.name == 'nt', 'Windows names are case-insensitive')
    def test_env_names_differing_by_case_are_both_kept(self):
        env = {'http_proxy': 'low', 'HTTP_PROXY': 'UP'}
        self.assertEqual(api._api_overlay(env=env), env)
        merged = api._api_opts(env=env)[1]
        self.assertEqual((merged['http_proxy'], merged['HTTP_PROXY']), ('low', 'UP'))

    def test_common_word_secret_keeps_identifiers(self):
        result = liteorche.run(self.plan(self.repo(), env={'API_KEY': 'test'}),
                               self.root / 'test-state.json', 'run-test', dry_run=True)
        self.assertEqual(result['steps'][0]['step_id'], 'add-tests')
        self.assertEqual(result['state_path'], str(self.root / 'test-state.json'))
        self.assertEqual(result['run_id'], 'run-test')

    def test_dry_run_boundary_secret_is_not_exposed(self):
        repo = self.repo()
        for pad in range(2700, 3080, 7):
            plan = self.plan(repo, env={'API_KEY': self.SECRET},
                             verify_cmd='x' * pad + self.SECRET + 'y' * 200)
            out = StringIO()
            liteorche.run(plan, self.root / 's.json', dry_run=True, out=out)
            self.assertNotIn(self.SECRET[:8], out.getvalue())
            for name in re.findall(r'full log: (.*?)\]', out.getvalue()):
                self.assertNotIn(self.SECRET, Path(name).read_text(encoding='utf-8'))

    def test_answered_request_is_not_reported_as_pending(self):
        self.fake_prepare()
        locks = []

        def launch(exe, script, path, store, env=None, ready_timeout=10.0):
            attempt = json.loads(Path(path).read_text(encoding='utf-8'))['attempt_id']
            store.write_state(dict(status=rt.WAITING_PERMISSION, attempt_id=attempt,
                                   permission_request_id='p1'))
            store.write_permission_request('p1', {'tool_name': 'x'})
            store.write_permission_response('p1', 'allow', attempt_id=attempt)
            locks.append(rt.acquire_lock(store.lock_path))

        self.mock(api.engine, 'launch_detached_supervisor', side_effect=launch)
        repo = self.repo()
        for index, func in enumerate((liteorche.run, liteorche.run_parallel)):
            with self.subTest(func=func.__name__):
                with self.assertRaises(LiteOrcheError) as ctx:
                    func(self.plan(repo), self.root / ('p%d.json' % index))
                step = ctx.exception.result['steps'][0]
                self.assertEqual((step['request_id'], step.get('pending')), ('', None))
                self.assertEqual(ctx.exception.code, 'approval_submitted')
        for lock in locks:
            lock.close()

    def test_verify_failure_text_and_state_match_baseline(self):
        self.fake_prepare()
        self.launcher(rt.COMPLETED)
        repo = self.repo()
        self.mock(api.engine, 'extract_reply', return_value=
                  'ID: add-tests\nStatus: done\nVerification: pass')
        noise = 'marker-' + self.SECRET + ' ' + 'z' * 300
        plan = self.plan(repo, env={'API_KEY': self.SECRET},
                         verify_cmd=[sys.executable, '-c',
                                     'import sys; print(%r); sys.exit(1)' % noise])
        path = self.root / 'plan.json'
        path.write_text(json.dumps(plan), encoding='utf-8')
        code, out, err = self.capture(
            cli.main, ['run', '--plan', str(path), '--state', str(self.root / 'v.json')])
        self.assertEqual(code, 1, err)
        self.assertNotIn('marker-', out)
        self.assertIn('verify_cmd failed (rc 1); log: ', out)
        saved = json.loads((self.root / 'v.json').read_text(encoding='utf-8'))
        self.assertIn(self.SECRET, saved['steps']['add-tests']['error'])
        self.assertNotIn('request_id', saved['steps']['add-tests'])
        with self.assertRaises(LiteOrcheError) as ctx:
            liteorche.run(path, self.root / 'v2.json')
        self.assertNotIn(self.SECRET, json.dumps(ctx.exception.result))

    def test_clipped_saved_error_does_not_expose_part_of_a_secret(self):
        text = 'e' * 290 + self.SECRET[:10]
        self.assertNotIn(self.SECRET[:10], api._clipped(text, 300, [self.SECRET]))

    def test_text_commands_show_saved_data_unredacted(self):
        store = self.worker(rt.WAITING_PERMISSION, permission_request_id='p')
        store.write_permission_request('p', {'tool_name': 'x', 'arg': self.SECRET})
        (store.worker_dir / 'launch-a.json').write_text(
            json.dumps({'env': {'API_KEY': self.SECRET}}), encoding='utf-8')
        lock = rt.acquire_lock(store.lock_path)
        self.addCleanup(lock.close)
        for argv in (['inspect', 'w'], ['wait', 'w', '--timeout', '0']):
            code, out, err = self.capture(cli.main, argv)
            self.assertIn(self.SECRET, out)

    def test_unencodable_approval_env_leaves_no_receipt_and_can_retry(self):
        bin_dir, _ = self.fake_cli('bin')
        store = self.retry_worker(env={'PATH': str(bin_dir)})
        receipt = store.control_dir / 'retry-a1'
        for bad in ({'BAD': '\udcff'}, {'BAD': 'x\0'}):
            with self.subTest(env=bad):
                with self.assertRaises(InvalidRequestError):
                    liteorche.approve('w', 'a1', 'a1', 'deny', env=bad)
                self.assertFalse(receipt.exists())
        with patch.object(api.engine, 'atomic_write_json', side_effect=ValueError('write failed')):
            with self.assertRaises(LiteOrcheError):
                liteorche.approve('w', 'a1', 'a1', 'deny')
        self.assertFalse(receipt.exists())
        self.launcher()
        liteorche.approve('w', 'a1', 'a1', 'deny', env={'BAD': 'ok'})
        self.assertTrue(receipt.exists())

    def test_start_timeout_receipt_blocks_later_approvals(self):
        bin_dir, _ = self.fake_cli('bin')
        store = self.retry_worker(env={'PATH': str(bin_dir)})
        receipt = store.control_dir / 'retry-a1'
        with patch.object(api.engine, 'start',
                          side_effect=TimeoutError('not ready')) as start:
            with self.assertRaises(LiteOrcheError):
                liteorche.approve('w', 'a1', 'a1', 'deny')
            self.assertTrue(receipt.read_text(encoding='utf-8'))
            for _ in range(2):
                with self.assertRaises(LiteOrcheError):
                    liteorche.approve('w', 'a1', 'a1', 'deny')
                self.assertTrue(receipt.read_text(encoding='utf-8'))
            self.assertEqual(start.call_count, 1)
        self.assertIsNone(liteorche.inspect('w')['pending'])
        with self.assertRaises(LiteOrcheError) as ctx:
            liteorche.wait('w', timeout=0)
        self.assertEqual(ctx.exception.code, 'approval_submitted')

    def test_reason_hiding_does_not_touch_ask_answer_or_verify_output(self):
        answer = "note: invalid status 'PENDING' from worker"
        phrase = "verify: invalid status 'PENDING' kept"

        def dispatch(run_id, spec, prompt, row, save, **kwargs):
            store = rt.WorkerStore(None, run_id, 'w1', home=kwargs.get('home'),
                                   env=kwargs.get('runtime_env'))
            store.write_state(dict(status=rt.COMPLETED, attempt_id='a1',
                                   last_message=answer))
            row['worker_id'] = 'w1'
            return 'w1'

        with patch.object(api.engine, 'dispatch', side_effect=dispatch):
            result = liteorche.ask('q', provider='fake',
                                   env={'API_TOKEN': 'secret-value-1234'})
        self.assertEqual(result['reply'], answer)
        repo = self.repo()
        plan = self.plan(repo, env={'API_TOKEN': 'secret-value-1234'},
                         verify_cmd=[sys.executable, '-c',
                                     'print(%r); raise SystemExit(1)' % phrase])
        self.fake_prepare()
        self.launcher(rt.COMPLETED)
        self.mock(orch, 'extract_reply', return_value=(
            'ID: add-tests\nStatus: done\nVerification: pass'))
        out = StringIO()
        with self.assertRaises(LiteOrcheError) as ctx:
            liteorche.run(plan, self.root / 'vstate.json', out=out)
        step = ctx.exception.result['steps'][0]
        self.assertEqual(step['verify_output'].strip(), phrase)
        self.assertIn(phrase, step['error'])
        self.assertNotIn('[REDACTED]', step['verify_output'])

    def test_empty_retry_receipt_is_pending_for_inspect_wait_and_approve(self):
        bin_dir, _ = self.fake_cli('bin')
        store = self.retry_worker(env={'PATH': str(bin_dir)})
        receipt = store.control_dir / 'retry-a1'
        receipt.write_text('', encoding='utf-8')
        inspected = liteorche.inspect('w')
        self.assertIsNotNone(inspected['pending'])
        self.assertEqual(inspected['pending']['request_id'], 'a1')
        with self.assertRaises(ApprovalRequiredError) as ctx:
            liteorche.wait('w', timeout=0)
        self.assertEqual(ctx.exception.code, 'waiting_for_approval')
        self.launcher()
        liteorche.approve('w', 'a1', 'a1', 'deny')
        self.assertTrue(receipt.read_text(encoding='utf-8'))

    def test_retry_receipt_works_without_hard_links(self):
        bin_dir, _ = self.fake_cli('bin')
        store = self.retry_worker(env={'PATH': str(bin_dir)})
        self.launcher()
        with patch.object(os, 'link', side_effect=OSError('Operation not supported')):
            liteorche.approve('w', 'a1', 'a1', 'deny')
        receipt = store.control_dir / 'retry-a1'
        self.assertTrue(receipt.read_text(encoding='utf-8'))
        self.assertEqual(list(store.control_dir.glob('retry-a1*.tmp')), [])

    def test_partial_receipt_write_leaves_nothing_and_empty_receipt_can_retry(self):
        bin_dir, _ = self.fake_cli('bin')
        store = self.retry_worker(env={'PATH': str(bin_dir)})
        receipt = store.control_dir / 'retry-a1'
        self.launcher()
        def partial_write(path, text):
            path.write_text(text[:2], encoding='utf-8')
            raise OSError('disk full')

        with patch.object(api.engine, '_write_retry_receipt', side_effect=partial_write):
            with self.assertRaises(LiteOrcheError):
                liteorche.approve('w', 'a1', 'a1', 'deny')
        self.assertFalse(receipt.exists())
        self.assertEqual(list(store.control_dir.glob('retry-a1*.tmp')), [])
        receipt.write_text('', encoding='utf-8')
        liteorche.approve('w', 'a1', 'a1', 'deny')
        self.assertTrue(receipt.exists())
        self.assertTrue(receipt.read_text(encoding='utf-8'))


class StructuredRedactionAndValidationTests(BoundaryHelpers):
    TRICKY = 'pa"ss\\word-9876\nsecond-line-4321'
    PIECES = ('word-9876', 'second-line-4321')

    def waiting_launcher(self):
        locks = []

        def launch(exe, script, path, store, env=None, ready_timeout=10.0):
            attempt = json.loads(Path(path).read_text(encoding='utf-8'))['attempt_id']
            store.write_state(dict(status=rt.WAITING_PERMISSION, attempt_id=attempt,
                                   permission_request_id='p1'))
            store.write_permission_request(
                'p1', {'tool_name': 'bash', 'tool_input': {'cmd': 'use ' + self.TRICKY}})
            locks.append(rt.acquire_lock(store.lock_path))

        self.mock(api.engine, 'launch_detached_supervisor', side_effect=launch)
        self.addCleanup(lambda: [lock.close() for lock in locks])

    def assert_hidden(self, text):
        for piece in self.PIECES:
            self.assertNotIn(piece, text)

    def test_quoted_multiline_secret_is_hidden_in_textified_requests(self):
        self.fake_prepare()
        self.waiting_launcher()
        repo = self.repo()
        plan = self.plan(repo, env={'PRIVATE_KEY': self.TRICKY})
        for index, func in enumerate((liteorche.run, liteorche.run_parallel)):
            with self.subTest(func=func.__name__):
                out = StringIO()
                with self.assertRaises(ApprovalRequiredError) as ctx:
                    func(plan, self.root / ('q%d.json' % index), out=out)
                error = ctx.exception
                self.assert_hidden(error.message + json.dumps(error.result) + out.getvalue())
                self.assertIn('[REDACTED]', error.result['output'])

    def test_resume_without_env_hides_secrets_saved_with_the_worker(self):
        self.fake_prepare()
        self.waiting_launcher()
        repo = self.repo()
        for index, func in enumerate((liteorche.run, liteorche.run_parallel)):
            with self.subTest(func=func.__name__):
                state = self.root / ('r%d.json' % index)
                with self.assertRaises(ApprovalRequiredError):
                    func(self.plan(repo), state, env={'API_KEY': self.TRICKY})
                out = StringIO()
                with self.assertRaises(ApprovalRequiredError) as ctx:
                    func(self.plan(repo), state, out=out)
                error = ctx.exception
                self.assert_hidden(error.message + json.dumps(error.result) + out.getvalue())

    def test_secrets_from_earlier_attempts_stay_hidden(self):
        store = self.worker(rt.COMPLETED, last_message='was ' + self.TRICKY)
        (store.worker_dir / 'launch-old.json').write_text(
            json.dumps({'env': {'API_KEY': self.TRICKY}}), encoding='utf-8')
        (store.worker_dir / 'launch-a.json').write_text(json.dumps({}), encoding='utf-8')
        self.assert_hidden(liteorche.reply('w')['reply'])

    def test_call_env_secrets_redacted_in_inspect_wait_reply(self):
        secret = 'api-env-secret-token'
        store = self.worker(rt.WAITING_PERMISSION, permission_request_id='p',
                            last_message='reply ' + secret)
        store.write_permission_request('p', {'tool_name': 'bash',
                                             'tool_input': {'cmd': 'echo ' + secret}})
        lock = rt.acquire_lock(store.lock_path)
        self.addCleanup(lock.close)
        env = {'API_TOKEN': secret}
        inspected = liteorche.inspect('w', env=env)
        self.assertNotIn(secret, json.dumps(inspected))
        self.assertIn('[REDACTED]', json.dumps(inspected))
        with self.assertRaises(ApprovalRequiredError) as ctx:
            liteorche.wait('w', timeout=0, env=env)
        error_text = ctx.exception.message + json.dumps(ctx.exception.result)
        self.assertNotIn(secret, error_text)
        self.assertIn('[REDACTED]', error_text)
        replied = liteorche.reply('w', env=env)
        self.assertNotIn(secret, json.dumps(replied))
        self.assertIn('[REDACTED]', replied['reply'])

    def test_choice_arguments_rejected_before_any_action(self):
        self.mock(api.engine, 'lookup',
                  side_effect=AssertionError('lookup must not run'))
        self.mock(api.engine, 'reply_result',
                  side_effect=AssertionError('reply must not run'))
        self.mock(api.engine, 'approve',
                  side_effect=AssertionError('approve must not run'))
        cases = [
            lambda: liteorche.reply('w', expect='s1', kind='imlp'),
            lambda: liteorche.reply('w', kind=None),
            lambda: liteorche.approve('w', 'a', 'p', 'alow'),
            lambda: liteorche.approve('w', 'a', 'p', True),
            lambda: liteorche.approve('w', 'a', 'p', 'allow', sandbox='everything'),
            lambda: liteorche.approve('w', 'a', 'p', 'allow', sandbox=''),
        ]
        for call in cases:
            with self.subTest(call=call):
                with self.assertRaises(InvalidRequestError) as ctx:
                    call()
                self.assertEqual((ctx.exception.code, ctx.exception.exit_code),
                                 ('invalid_request', 2))

    def test_shared_redaction_matches_newline_styles_both_ways(self):
        from liteorche.platform_compat import redact
        cases = [
            ('first\nsecond\nthird', 'x first\r\nsecond\r\nthird y'),
            ('first\r\nsecond', 'x first\nsecond y'),
            ('first\rsecond', 'x first\nsecond y'),
            ('first\nsecond', 'x first\rsecond y'),
        ]
        for secret, text in cases:
            with self.subTest(secret=secret, text=text):
                self.assertEqual(redact(text, [secret]), 'x [REDACTED] y')

    def test_redaction_matches_any_newline_run_full_and_trailing(self):
        from liteorche.platform_compat import redact
        secret = 'first\nsecond'
        for line_break in ('\n', '\r\n', '\r', '\r\r\n', '\n\n'):
            with self.subTest(line_break=repr(line_break)):
                text = 'x first' + line_break + 'second y'
                self.assertEqual(redact(text, [secret]), 'x [REDACTED] y')
                trailing = 'x first' + line_break + 'sec'
                self.assertEqual(redact(trailing, [secret], mask_trailing=True),
                                 'x [REDACTED]')

    def test_redaction_collapses_newline_runs_and_prefers_longest_normalized(self):
        from liteorche.platform_compat import redact
        cases = [
            ('aa\n\nbb', 'aa\nbb'),
            ('aa\n\nbb', 'aa\r\r\nbb'),
            ('first\r\r\nsecond', 'first\nsecond'),
            ('first\nsecond', 'first\r\n\r\nsecond'),
        ]
        for secret, text in cases:
            with self.subTest(secret=secret, text=text):
                self.assertEqual(redact(text, [secret]), '[REDACTED]')
        s1 = 'line1\r\nline2\r\nline3'
        s2 = 'line1\nline2\nline34'
        self.assertEqual(redact('x line1\nline2\nline34 y', [s1, s2]),
                         'x [REDACTED] y')
        self.assertEqual(redact('x aa\nbb y', ['aa\r\nbb', 'aa\nbb']),
                         'x [REDACTED] y')

    def test_boundary_secrets_skip_newline_only_and_short_stripped_forms(self):
        from liteorche.platform_compat import redact, secret_values
        self.assertEqual(secret_values({'API_KEY': '\r\n\r\n'}), ['\r\n\r\n'])
        for secret in ('\r\n\r\n', '\n\n\n\n'):
            forms = api._secrets({'API_KEY': secret})
            self.assertEqual(forms, [])
            for text in ('hello\r\nworld\r\n', 'para1\n\npara2'):
                self.assertEqual(redact(text, forms), text)
        forms = api._secrets({'API_KEY': '  a\n'})
        self.assertEqual(forms, [])
        self.assertEqual(redact('cat and hat', forms), 'cat and hat')
        forms = api._secrets({'API_KEY': '  abcd  '})
        self.assertIn('abcd', forms)
        self.assertEqual(api._secrets({'API_KEY': '  abc  '}), [])

    def test_redaction_time_is_linear_on_newline_runs_and_large_text(self):
        from liteorche.platform_compat import redact
        start = time.monotonic()
        text = 'a' + '\n' * 20000 + 'c'
        self.assertEqual(redact(text, ['a\n\n\nb']), text)
        self.assertEqual(redact('x first' + '\n' * 20000 + 'sec', ['first\nsecond'],
                                mask_trailing=True), 'x [REDACTED]')
        self.assertLess(time.monotonic() - start, 5.0)
        large = 'x' * 5_000_000
        start = time.monotonic()
        self.assertEqual(redact(large, ['boundary-secret-value'], mask_trailing=True),
                         large)
        self.assertLess(time.monotonic() - start, 5.0)

    def test_run_json_verify_output_hides_newline_variants(self):
        self.fake_prepare()
        self.launcher(rt.COMPLETED)
        repo = self.repo()
        self.mock(api.engine, 'extract_reply', return_value=
                  'ID: add-tests\nStatus: done\nVerification: pass')
        secret = 'first\nsecond'
        for index, line_break in enumerate(('\n', '\r\n', '\r', '\r\r\n', '\n\n')):
            with self.subTest(line_break=repr(line_break)):
                script = ('import sys; sys.stdout.write("x first" + %r + "second y\\n")'
                          % line_break)
                plan = self.plan(repo, env={'API_KEY': secret},
                                 verify_cmd=[sys.executable, '-c', script])
                plan_path = self.root / ('nl_plan_%d.json' % index)
                plan_path.write_text(json.dumps(plan), encoding='utf-8')
                code, out, err = self.capture(
                    cli.main, ['run', '--plan', str(plan_path), '--state',
                               str(self.root / ('nl_state_%d.json' % index)),
                               '--run-id', 'rnl%d' % index, '--json'])
                self.assertEqual(code, 0, out + err)
                result = json.loads(out)['result']
                self.assertEqual(result['steps'][0]['verify_output'], 'x [REDACTED] y')
                self.assertNotIn(secret, out + err)

    def test_pem_key_with_trailing_newline_and_id_line_through_run_json(self):
        self.fake_prepare()
        self.launcher(rt.COMPLETED)
        repo = self.repo()
        key = ('-----BEGIN PRIVATE KEY-----\n'
               'MIIEvQIBADANBgkqhkiG9w0BAQEFAASC\n'
               '-----END PRIVATE KEY-----\n')
        self.mock(api.engine, 'extract_reply', return_value=
                  'ID: add-tests\nStatus: done\nVerification: pass')
        script = ('import os, sys; sys.stdout.write(os.environ["API_KEY"] + '
                  '"\\nID: S1\\nStatus: done\\nVerification: pass\\n")')
        plan = self.plan(repo, env={'API_KEY': key},
                         verify_cmd=[sys.executable, '-c', script])
        plan_path = self.root / 'pem_plan.json'
        plan_path.write_text(json.dumps(plan), encoding='utf-8')
        code, out, err = self.capture(
            cli.main, ['run', '--plan', str(plan_path), '--state',
                       str(self.root / 'pem_state.json'),
                       '--run-id', 'rpem', '--json'])
        self.assertEqual(code, 0, out + err)
        result = json.loads(out)['result']
        verify = result['steps'][0]['verify_output']
        self.assertNotIn('BEGIN PRIVATE KEY', verify)
        self.assertNotIn('MIIEvQIBADANBgkqhkiG9w0BAQEFAASC', verify)
        self.assertIn('[REDACTED]', verify)
        self.assertIn('ID: S1', verify)
        self.assertNotIn('BEGIN PRIVATE KEY', out + err)

    def test_reply_redacts_multiline_secret_in_escaped_forms(self):
        pem = '-----BEGIN KEY-----\nAAAABBBBCCCC\n-----END KEY-----'
        single = 'pa"ss\\word-9876'
        cases = [
            ('trailing-newline-json', pem + '\n', json.dumps({'k': pem})),
            ('crlf-json', pem.replace('\n', '\r\n') + '\r\n', json.dumps({'k': pem})),
            ('repr', pem + '\n', repr(pem)),
            ('nested-json', pem + '\n', json.dumps(json.dumps({'k': pem}))),
            ('single-literal', single, 'x ' + single + ' y'),
            ('single-repr', single, 'x ' + repr(single) + ' y'),
            ('single-json', single, 'x ' + json.dumps(single) + ' y'),
        ]
        for index, (name, env_secret, text) in enumerate(cases):
            with self.subTest(case=name):
                worker_id = 'w%d' % index
                store = self.worker(rt.COMPLETED, worker_id=worker_id,
                                    last_message='prefix ' + text + ' suffix')
                (store.worker_dir / 'launch-a.json').write_text(
                    json.dumps({'env': {'API_KEY': env_secret}}), encoding='utf-8')
                result = liteorche.reply(worker_id)
                reply = result['reply']
                self.assertNotIn('AAAABBBBCCCC', reply)
                self.assertNotIn('-----BEGIN KEY-----', reply)
                self.assertNotIn('word-9876', reply)
                self.assertIn('[REDACTED]', reply)
                self.assertIn('prefix', reply)
                self.assertIn('suffix', reply)

    def test_run_json_redacts_multiline_secret_in_escaped_forms(self):
        self.fake_prepare()
        self.launcher(rt.COMPLETED)
        repo = self.repo()
        self.mock(api.engine, 'extract_reply', return_value=
                  'ID: add-tests\nStatus: done\nVerification: pass')
        pem = '-----BEGIN KEY-----\nAAAABBBBCCCC\n-----END KEY-----'
        single = 'pa"ss\\word-9876'
        cases = [
            ('trailing-newline-json', pem + '\n', json.dumps({'k': pem})),
            ('crlf-json', pem.replace('\n', '\r\n') + '\r\n', json.dumps({'k': pem})),
            ('repr', pem + '\n', repr(pem)),
            ('nested-json', pem + '\n', json.dumps(json.dumps({'k': pem}))),
            ('single-literal', single, 'x ' + single + ' y'),
            ('single-repr', single, 'x ' + repr(single) + ' y'),
            ('single-json', single, 'x ' + json.dumps(single) + ' y'),
        ]
        for index, (name, env_secret, text) in enumerate(cases):
            with self.subTest(case=name):
                output = 'prefix ' + text + ' suffix\n'
                script = 'import sys; sys.stdout.write(%r)' % output
                plan = self.plan(repo, env={'API_KEY': env_secret},
                                 verify_cmd=[sys.executable, '-c', script])
                plan_path = self.root / ('form_plan_%d.json' % index)
                plan_path.write_text(json.dumps(plan), encoding='utf-8')
                code, out, err = self.capture(
                    cli.main, ['run', '--plan', str(plan_path), '--state',
                               str(self.root / ('form_state_%d.json' % index)),
                               '--run-id', 'rform%d' % index, '--json'])
                self.assertEqual(code, 0, out + err)
                verify = json.loads(out)['result']['steps'][0]['verify_output']
                self.assertNotIn('AAAABBBBCCCC', verify)
                self.assertNotIn('-----BEGIN KEY-----', verify)
                self.assertNotIn('word-9876', verify)
                self.assertIn('[REDACTED]', verify)
                self.assertIn('prefix', verify)
                self.assertIn('suffix', verify)

    def test_redaction_time_is_linear_on_finding_slow_inputs(self):
        from liteorche.platform_compat import redact
        start = time.monotonic()
        secret = 'BEGIN_TMPL\n\\n\nEND_TMPL'
        text = 'BEGIN_TMPL' + '\\n' * 20000 + 'X'
        self.assertEqual(redact(text, [secret]), text)
        secret2 = 'BEGIN_TMPL\n\\n\n\\n\n\\n\n\\n\nEND_TMPL'
        text2 = 'BEGIN_TMPL\n\\n\n\\n\n\\n\n\\n\nX'
        self.assertEqual(redact(text2, [secret2]), text2)
        self.assertLess(time.monotonic() - start, 2.0)

    def test_redaction_matches_mixed_json_ensure_ascii_nesting(self):
        from liteorche.platform_compat import redact
        for secret in ('한"글-secret-9876', 'café\\pass\nline2'):
            for inner_ascii in (True, False):
                for outer_ascii in (True, False):
                    with self.subTest(secret=secret, inner=inner_ascii,
                                      outer=outer_ascii):
                        text = json.dumps(
                            {'payload': json.dumps(
                                {'k': secret}, ensure_ascii=inner_ascii)},
                            ensure_ascii=outer_ascii)
                        redacted = redact(text, [secret])
                        self.assertIn('[REDACTED]', redacted)
                        self.assertNotIn('secret-9876', redacted)
                        self.assertNotIn('pass', redacted)

    def test_redaction_matches_repr_quote_escapes_from_outer_context(self):
        from liteorche.platform_compat import redact
        cases = [
            "it's-a-secret-9876\nsecond-line-4321",
            "Xy7'topsecret-pass",
        ]
        for secret in cases:
            for prefix in ('cmd="run" ', 'user="bob" pw='):
                with self.subTest(secret=secret, prefix=prefix):
                    text = repr(prefix + secret)
                    redacted = redact(text, [secret])
                    self.assertIn('[REDACTED]', redacted)
                    self.assertNotIn(secret, redacted)
                    self.assertNotIn("topsecret-pass", redacted)
                    self.assertNotIn('second-line-4321', redacted)

    def test_trailing_redaction_handles_odd_backslashes_and_partial_escapes(self):
        from liteorche.platform_compat import redact
        secret = 'a"foo\\\r\nbar-secret-1234'
        truncated = 'err: a\\"foo\\\\\\nbar-secret-'
        self.assertEqual(api._redact_result({'error': truncated}, [secret]),
                         {'error': 'err: [REDACTED]'})
        self.assertEqual(redact(truncated, [secret], mask_trailing=True),
                         'err: [REDACTED]')
        pem = '-----BEGIN KEY-----\r\nAAAABBBBCCCC\r\n-----END KEY-----'
        for encoded in (json.dumps({'k': pem}),
                        json.dumps(json.dumps({'k': pem}))):
            style = encoded.replace('\\r\\n', '\\n')
            cut = style.index('AAAABBBB') + len('AAAABBBB')
            truncated = style[:style.index('\\', cut) + 1]
            with self.subTest(encoded=encoded[:12]):
                redacted = redact(truncated, [pem], mask_trailing=True)
                self.assertIn('[REDACTED]', redacted)
                self.assertTrue(redacted.startswith(
                    truncated[:truncated.index('-----BEGIN')]))
                self.assertTrue(redacted.endswith('[REDACTED]'))
        for tail in ('\\', '\\u00', '\\x4'):
            with self.subTest(tail=tail):
                self.assertEqual(redact('x prefix-sec' + tail,
                                        ['prefix-secret-1234'], mask_trailing=True),
                                 'x [REDACTED]')

    def test_randomized_secret_forms_never_leak_and_plain_text_unchanged(self):
        from liteorche.platform_compat import redact
        rng = random.Random(20261228)
        alphabet = ('a', 'b', 'C', '7', '-', '_', "'", '"', '\\', '\r',
                    '\n', '\t', '한', 'é', '😀', '\u0001')

        def transform(text):
            for _ in range(rng.randint(0, 3)):
                op = rng.choice(('json_true', 'json_false', 'repr'))
                if op == 'json_true':
                    text = json.dumps(text, ensure_ascii=True)
                elif op == 'json_false':
                    text = json.dumps(text, ensure_ascii=False)
                else:
                    text = repr(text)
            return text

        for index in range(400):
            marker = 'M%04d' % index
            lead = rng.choice(('', '', 'n', 'r', 't', 'x41', 'u0041'))
            ending = rng.choice(('', '', '', '\\u123', '\\x7', '\\u',
                                 '\\x', '\\u12', '\\x4'))
            secret = (marker + lead
                      + ''.join(rng.choice(alphabet)
                                for _ in range(rng.randint(0, 10)))
                      + ending)
            prefix = rng.choice(('pre ', '', 'x\n', '"', '\\'))
            suffix = rng.choice((' post', '', '\nend', "'", '\\'))
            text = transform(prefix + secret + suffix)
            with self.subTest(index=index, secret=secret, text=text):
                redacted = redact(text, [secret])
                self.assertNotIn(marker, redacted)
                self.assertIn('[REDACTED]', redacted)
                plain = transform('plain text without secret ' + str(index))
                self.assertEqual(redact(plain, [secret]), plain)
                self.assertEqual(redact(plain, [secret], mask_trailing=True), plain)

        # Keys stored on one line with literal \n sequences.
        for key in ('KEYSTORE\\nAAAABBBB\\nEND-12345\\n',
                    'tok98765\\n\\n\\n'):
            marker = 'KEYSTORE' if key.startswith('KEY') else 'tok98765'
            printed = key.replace('\\n', '\n')
            for out in (key, printed, printed.rstrip('\n'),
                        json.dumps(printed), repr(key)):
                with self.subTest(key=key, out=out[:24]):
                    redacted = redact(out, [key])
                    self.assertNotIn(marker, redacted)
                    self.assertIn('[REDACTED]', redacted)

        # Secrets directly after a backslash (Windows paths and DOMAIN\user).
        for secret in ('npm_Abc123456789', 'password-98765',
                       'rk_live_9876543210', 'test1234pw'):
            for text in ('C:\\cache\\' + secret,
                         'DOMAIN\\' + secret,
                         'C:\\Users\\dev\\.secrets\\' + secret):
                for depth in range(4):
                    out = text
                    for _ in range(depth):
                        out = rng.choice((json.dumps, repr))(out)
                    with self.subTest(secret=secret, text=text, depth=depth):
                        redacted = redact(out, [secret])
                        self.assertNotIn(secret, redacted)
                        self.assertIn('[REDACTED]', redacted)

        # Every cut position for trailing fragments, including surrogate halves.
        trailing_secrets = (
            'TRL1-secret-😀-tail-9876',
            'TRL2-quote"and\\slash-1234',
            'TRL3-multi\nline\r\nsecret-5678',
            'TRL4-----BEGIN KEY-----\\nAAAABBBB\\n-----END KEY-----\\n',
        )
        for secret in trailing_secrets:
            marker = secret[:4]
            variants = (
                'pre ' + secret,
                'pre ' + json.dumps(secret, ensure_ascii=True),
                'pre ' + json.dumps(secret, ensure_ascii=False),
                'pre ' + json.dumps(json.dumps(secret, ensure_ascii=True)),
                'pre ' + repr(secret),
            )
            for out in variants:
                for cut in range(len(out) + 1):
                    truncated = out[:cut]
                    if marker not in truncated:
                        continue
                    with self.subTest(secret=secret, cut=cut, out=out[:24]):
                        redacted = redact(truncated, [secret],
                                          mask_trailing=True)
                        self.assertNotIn(marker, redacted)
                        self.assertIn('[REDACTED]', redacted)

    def test_redaction_masks_secret_after_backslash_in_all_views(self):
        from liteorche.platform_compat import redact
        cases = [
            ('npm_9a8b7c6d5e4f', 'C:\\Users\\dev\\.secrets\\npm_9a8b7c6d5e4f'),
            ('rk_live_9876543210', '\\\\server\\share\\rk_live_9876543210'),
            ('token-secret-98765', 'C:\\cache\\token-secret-98765'),
            ('x41-secret-value', 'C:\\dir\\x41-secret-value'),
            ('u0041-secret-value', 'C:\\dir\\u0041-secret-value'),
        ]
        for secret, text in cases:
            for out in (text, json.dumps(text), json.dumps(json.dumps(text)),
                        repr(text)):
                with self.subTest(secret=secret, out=out):
                    redacted = redact(out, [secret])
                    self.assertNotIn(secret, redacted)
                    self.assertIn('[REDACTED]', redacted)

    def test_short_canonical_secrets_are_masked_only_literally(self):
        from liteorche.platform_compat import redact
        cases = [
            ('C:\\\\', 'C: is a drive'),
            (r'\\\a', 'a and A'),
            (r'\u0041/\x41', 'A/A and A'),
            (r'a\n\n', 'a\n and ann'),
            (r'a\b\c', 'abc'),
        ]
        for secret, plain in cases:
            with self.subTest(secret=secret):
                self.assertEqual(redact('x ' + secret + ' y', [secret]),
                                 'x [REDACTED] y')
                self.assertEqual(redact(plain, [secret]), plain)
                self.assertEqual(redact(plain, [secret], mask_trailing=True),
                                 plain)

    def test_trailing_redaction_masks_cuts_between_surrogate_halves(self):
        from liteorche.platform_compat import redact
        secret = 'super-secret-prefix-😀-tail-9876'
        marker = 'super-secret-prefix-'
        for out in (json.dumps('pre ' + secret, ensure_ascii=True),
                    json.dumps(json.dumps('pre ' + secret, ensure_ascii=True),
                               ensure_ascii=True)):
            for cut in range(len(out) + 1):
                truncated = out[:cut]
                if marker not in truncated:
                    continue
                with self.subTest(cut=cut, truncated=truncated[-24:]):
                    redacted = redact(truncated, [secret], mask_trailing=True)
                    self.assertNotIn(marker, redacted)
                    self.assertIn('[REDACTED]', redacted)
                    result = api._redact_result({'error': truncated}, [secret])
                    self.assertNotIn(marker, result['error'])

    def test_redaction_matches_literal_newline_key_and_keeps_line_breaks(self):
        from liteorche.platform_compat import redact
        key = '-----BEGIN KEY-----\\nAAAABBBB\\n-----END KEY-----\\n'
        printed = key.replace('\\n', '\n')
        for out in (printed, printed.rstrip('\n'), json.dumps(printed),
                    json.dumps(json.dumps(printed))):
            with self.subTest(out=out[:20]):
                redacted = redact(out, [key])
                self.assertNotIn('AAAABBBB', redacted)
                self.assertIn('[REDACTED]', redacted)
        self.assertEqual(redact(printed, [key]), '[REDACTED]\n')
        self.assertEqual(redact('tok12345\n\n\nID: S1', ['tok12345\n\n\n']),
                         '[REDACTED]\n\n\nID: S1')
        self.assertEqual(redact('tok12345\n\n\nID: S1',
                                ['tok12345\\n\\n\\n']),
                         '[REDACTED]\n\n\nID: S1')

    def test_redaction_time_is_linear_on_backslash_paths(self):
        from liteorche.platform_compat import redact
        line = 'C:\\users\\dev\\project\\file.py: ' \
               'C:\\xampp\\htdocs\\index.php\n'
        text = line * 80000
        start = time.monotonic()
        self.assertEqual(redact(text, ['npm_9a8b7c6d5e4f']), text)
        self.assertLess(time.monotonic() - start, 5.0)

    def test_incomplete_escape_endings_are_masked_fully_but_not_overmasked(self):
        from liteorche.platform_compat import redact
        cases = [
            ('CORP\\u123', 'The CORP network is fine. CORPORATE docs updated.'),
            ('Password\\x7', 'Password is here; passwords work.'),
            ('clé-9876\\x7', 'clé-9876 is a label'),
        ]
        for secret, plain in cases:
            for out in (secret, json.dumps(secret),
                        json.dumps(secret, ensure_ascii=False),
                        json.dumps(json.dumps(secret)), repr(secret),
                        json.dumps({'k': secret})):
                with self.subTest(secret=secret, out=out):
                    redacted = redact(out, [secret])
                    self.assertNotIn(secret, redacted)
                    self.assertIn('[REDACTED]', redacted)
                    self.assertNotIn('\\u123', redacted)
                    self.assertNotIn('\\x7', redacted)
            with self.subTest(plain=plain):
                self.assertEqual(redact(plain, [secret]), plain)
                self.assertEqual(redact(plain, [secret], mask_trailing=True),
                                 plain)

    def test_literal_backslash_secret_does_not_mask_real_newlines(self):
        from liteorche.platform_compat import redact
        secret = 'C:\\new\\secret'
        forms = api._secrets({'API_KEY': secret})
        self.assertEqual(redact('x ' + secret + ' y', forms), 'x [REDACTED] y')
        ordinary = 'x C:\nnew\\secret y'
        self.assertEqual(redact(ordinary, forms), ordinary)
        self.assertEqual(redact(ordinary, forms, mask_trailing=True), ordinary)

    def auto_approval(self, first, second):
        bin_dir, _ = self.fake_cli('bin%d' % len(list(self.root.glob('bin*'))))
        store = self.retry_worker(env={'PATH': str(bin_dir)}, data=first)
        locks = []

        def launch(exe, script, path, store_obj, env=None, ready_timeout=10.0):
            attempt = json.loads(Path(path).read_text(encoding='utf-8'))['attempt_id']
            store_obj.write_state(dict(status=rt.WAITING_PERMISSION, attempt_id=attempt,
                                       permission_request_id='p2'))
            store_obj.write_permission_request('p2', second)
            locks.append(rt.acquire_lock(store_obj.lock_path))

        with patch.object(api.engine, 'launch_detached_supervisor', side_effect=launch):
            liteorche.approve('w', 'a1', 'p1', 'allow')
        granted = list(store.control_dir.glob('*/*.res.json'))
        for lock in locks:
            lock.close()
        return bool(granted)

    def test_auto_approval_needs_type_exact_unredacted_requests(self):
        def request(value, **extra):
            return dict({'tool_name': 'Read', 'tool_input': {'n': value}}, **extra)

        cases = [(request(1), request(1), True), (request(1), request(True), False),
                 (request(1), request(1.0), False),
                 (request(1, tool_name='[REDACTED]'), request(1, tool_name='[REDACTED]'), False),
                 (request(1), request(1, note='[REDACTED]'), False),
                 ({'tool_name': 'Read'}, {'tool_name': 'Read'}, False)]
        for index, (first, second, expected) in enumerate(cases):
            with self.subTest(case=index):
                (self.home / 'runs').exists() and shutil.rmtree(str(self.home / 'runs'))
                self.assertEqual(self.auto_approval(first, second), expected)

    def test_invalid_env_is_rejected_before_anything_is_recorded(self):
        bin_dir, _ = self.fake_cli('bin')
        store = self.retry_worker(env={'PATH': str(bin_dir)})
        launches = self.launcher()
        for env in ({'A=B': 'x'}, {'': 'x'}, {'A\0': 'x'}, {'A': 'x\0'}, {'A': 1}, ['A']):
            with self.subTest(env=env):
                with self.assertRaises(InvalidRequestError):
                    liteorche.approve('w', 'a1', 'a1', 'deny', env=env)
                with self.assertRaises(InvalidRequestError):
                    liteorche.ask('q', provider='fake', env=env)
        self.assertFalse((store.control_dir / 'retry-a1').exists())
        self.assertEqual(launches, [])

    def test_spawn_rejection_releases_the_reservation(self):
        bin_dir, _ = self.fake_cli('bin')
        store = self.retry_worker(env={'PATH': str(bin_dir)})
        with patch('liteorche.supervisor.detached_popen',
                   side_effect=ValueError('illegal environment variable name')):
            with self.assertRaises(LiteOrcheError):
                liteorche.approve('w', 'a1', 'a1', 'deny')
        self.assertFalse((store.control_dir / 'retry-a1').exists())

    def test_unknown_decision_leaves_the_request_pending(self):
        store = self.worker(rt.WAITING_PERMISSION, permission_request_id='p')
        store.write_permission_request('p', {'tool_name': 'x'})
        lock = rt.acquire_lock(store.lock_path)
        self.addCleanup(lock.close)
        (store.worker_dir / 'launch-a.json').write_text(json.dumps(
            {'provider_name': 'claude', 'spec': {}}), encoding='utf-8')
        for kwargs in (dict(decision='alow'), dict(decision=True),
                       dict(decision='allow', sandbox='everything')):
            with self.subTest(kwargs=kwargs):
                with self.assertRaises(InvalidRequestError):
                    liteorche.approve('w', 'a', 'p', **kwargs)
        self.assertEqual(list(store.control_dir.glob('*/*.res.json')), [])

    def test_wrongly_typed_ids_and_timeouts_are_rejected_before_launch(self):
        launches = self.launcher()
        repo = self.repo()
        for call in (lambda: liteorche.run(self.plan(repo), self.root / 'i.json', 7),
                     lambda: liteorche.run(self.plan(repo), self.root / 'i.json', 'a/b'),
                     lambda: liteorche.run_parallel(self.plan(repo), self.root / 'i.json', 'a/b'),
                     lambda: liteorche.ask('q', provider='fake', timeout='5')):
            with self.assertRaises(InvalidRequestError):
                call()
        self.assertFalse((self.root / 'i.json').exists())
        self.assertEqual(launches, [])

    def test_relative_home_is_absolute_for_children(self):
        seen = []

        def dispatch(run_id, spec, prompt, row, save, *args, **kwargs):
            seen.append(kwargs)
            raise ValueError('stop here')

        self.mock(api.engine, 'dispatch', side_effect=dispatch)
        previous = os.getcwd()
        os.chdir(str(self.root))
        try:
            with self.assertRaises(LiteOrcheError):
                liteorche.ask('q', provider='fake', home='rel', env={'X': '1'})
        finally:
            os.chdir(previous)
        expected = str(self.root / 'rel' / '.liteorche')
        self.assertEqual(seen[0]['env']['LITEORCHE_HOME'], expected)
        self.assertEqual(seen[0]['runtime_env']['LITEORCHE_HOME'], expected)
        self.assertEqual(str(seen[0]['home']), str(self.root / 'rel'))

    def test_relative_env_liteorche_home_is_absolute_at_api_entry(self):
        repo = self.repo()
        caller = self.root / 'caller'
        caller.mkdir()
        plan = {'cwd': str(repo), 'steps': [
            {'step_id': 's1', 'title': 'One', 'provider': 'fake', 'brief': 'do',
             'allow': ['a.txt'], 'verify_cmd': ['py', '-c', 'pass'],
             'env': {'STEP_Y': '2'}}]}
        dispatch_calls, verify_calls = [], []

        def dispatch(run_id, spec, prompt, row, save, *args, **kwargs):
            dispatch_calls.append(kwargs)
            row['worker_id'] = 'w1'
            return 'w1'

        def verify(cmd, cwd, timeout=540, env=None):
            verify_calls.append(env)
            return 0, ''

        self.mock(api.engine, 'dispatch', side_effect=dispatch)
        self.mock(api.engine, 'run_verify', side_effect=verify)

        def fake_step(run, step, row):
            run.start_worker_phase(step, row, 'impl', step['step_id'], step['title'],
                                   step['provider'], step['brief'], 'impl')
            run.verify_step(step, row)
            row.update(status='DONE', changed=[], verify_rc=0)
            run.save()

        previous = os.getcwd()
        os.chdir(str(caller))
        try:
            with patch.object(orch.Run, 'run_step', fake_step):
                liteorche.run(plan, self.root / 'rel_env_state.json', run_id='rrelenv',
                              env={'LITEORCHE_HOME': 'relhome'})
        finally:
            os.chdir(previous)
        expected = str(caller / 'relhome')
        for passed in (dispatch_calls[0]['env'], verify_calls[0]):
            self.assertEqual(passed['LITEORCHE_HOME'], expected)
            self.assertTrue(os.path.isabs(passed['LITEORCHE_HOME']))

    @unittest.skipIf(os.name == 'nt', 'The fake provider is a POSIX script')
    def test_guide_python_example_runs_as_written(self):
        repository = Path(__file__).resolve().parents[1]
        guide = (repository / 'docs' / 'guide.md').read_text(encoding='utf-8')
        code = re.search(r'### Python API.*?```python\n(.*?)```', guide, re.S).group(1)
        user = self.root / 'user'
        shutil.copytree(str(repository / 'skills' / 'orche-lite'),
                        str(user / '.agents' / 'skills' / 'orche-lite'),
                        ignore=shutil.ignore_patterns('__pycache__'))
        bin_dir = self.root / 'codex-bin'
        bin_dir.mkdir()
        fake = bin_dir / 'codex'
        records = [{'type': 'thread.started', 'thread_id': 't1'},
                   {'type': 'item.completed',
                    'item': {'type': 'agent_message', 'text': 'fake answer'}},
                   {'type': 'turn.completed'}]
        fake.write_text('#!%s\nimport sys\nsys.stdin.read()\nprint(%r)\n' % (
            sys.executable, '\n'.join(json.dumps(r) for r in records)), encoding='utf-8')
        fake.chmod(0o755)
        env = {k: v for k, v in os.environ.items()
               if k not in ('PYTHONPATH', 'LITEORCHE_HOME')}
        env.update(HOME=str(user), PATH=str(bin_dir) + os.pathsep + env.get('PATH', ''),
                   PYTHONDONTWRITEBYTECODE='1')
        done = subprocess.run([sys.executable, '-c', code], cwd=str(self.root), env=env,
                              capture_output=True, text=True, timeout=60)
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual(done.stdout.strip(), 'fake answer')


class GitEnvironmentAndReplyReasonTests(BoundaryHelpers):
    def replying_launcher(self, reply, litter=False):
        def launch(exe, script, path, store, env=None, ready_timeout=10.0):
            data = json.loads(Path(path).read_text(encoding='utf-8'))
            if litter:
                (Path(data['spec']['cwd']) / '.DS_Store').write_text('x', encoding='utf-8')
            store.write_state(dict(status=rt.COMPLETED, attempt_id=data['attempt_id'],
                                   last_message=reply))

        self.mock(api.engine, 'launch_detached_supervisor', side_effect=launch)

    def test_api_env_home_does_not_change_the_engine_git_checks(self):
        self.fake_prepare()
        user = self.root / 'user'
        user.mkdir()
        (user / 'ignore').write_text('.DS_Store\n', encoding='utf-8')
        (user / '.gitconfig').write_text(
            '[core]\n\texcludesfile = %s\n' % (user / 'ignore').as_posix(), encoding='utf-8')
        other = self.root / 'other'
        other.mkdir()
        ambient = patch.dict(os.environ, HOME=str(user), USERPROFILE=str(user),
                             XDG_CONFIG_HOME=str(user / 'xdg'))
        ambient.start()
        self.addCleanup(ambient.stop)
        repo = self.repo()
        self.replying_launcher('ID: add-tests\nStatus: done\nVerification: pass', litter=True)
        env = {'HOME': str(other), 'USERPROFILE': str(other)}
        parallel = liteorche.run_parallel(self.plan(repo), self.root / 'p.json', env=env)
        self.assertEqual(parallel['status'], 'completed')
        (repo / '.DS_Store').write_text('x', encoding='utf-8')
        result = liteorche.run(self.plan(repo), self.root / 's.json', env=env)
        self.assertEqual(result['status'], 'completed')

    def test_reason_built_from_a_reply_hides_normalized_secrets(self):
        secret = 'Super*Secret`-AbC123'
        self.fake_prepare()
        self.replying_launcher('ID: add-tests\nStatus: blocked: token %s rejected\n'
                               'Verification: pass' % secret)
        repo = self.repo()
        workers = []
        for index, func in enumerate((liteorche.run, liteorche.run_parallel)):
            with self.subTest(func=func.__name__):
                out = StringIO()
                with self.assertRaises(LiteOrcheError) as ctx:
                    func(self.plan(repo, env={'API_TOKEN': secret}),
                         self.root / ('s%d.json' % index), out=out)
                error = ctx.exception
                text = error.message + json.dumps(error.result) + out.getvalue()
                self.assertNotIn('secret-abc123', text.lower())
                self.assertIn("invalid status 'blocked: token [redacted] rejected'",
                              text.lower())
                workers.append(error.result['steps'][0]['worker_id'])
        store = rt.WorkerStore(None, ctx.exception.result['run_id'], workers[-1])
        (store.worker_dir / 'launch-old.json').write_text(
            json.dumps({'env': {'API_TOKEN': secret}}), encoding='utf-8')
        with self.assertRaises(InvalidRequestError) as ctx:
            liteorche.reply(workers[-1], expect='add-tests')
        self.assertNotIn('secret-abc123', (ctx.exception.message
                                           + json.dumps(ctx.exception.result)).lower())


if __name__ == '__main__':
    unittest.main()
