"""--json envelope for run, run-parallel, merge and clean."""

from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
import errno
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

SCRIPTS = Path(__file__).resolve().parents[1] / 'skills' / 'orche-lite' / 'scripts'
sys.path.insert(0, str(SCRIPTS))
try:
    from liteorche import api, cli, orchestration as orch, parallel_run
    from liteorche import runtime as rt, worktrees as wt
    from liteorche.git_checks import GitError
finally:
    sys.path.pop(0)


class JsonRunsTestBase(unittest.TestCase):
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

    def invoke(self, *args, code=0):
        out, err = StringIO(), StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            result = cli.main(list(map(str, args)))
        self.assertEqual(result, code, err.getvalue())
        self.assertEqual(out.getvalue().count('\n'), 1, out.getvalue())
        data = json.loads(out.getvalue())
        self.assertEqual(set(data), {'schema_version', 'ok', 'command', 'exit_code',
                                     'result', 'error'})
        self.assertEqual((data['schema_version'], data['ok'], data['command'], data['exit_code']),
                         (1, code == 0, args[0], code))
        self.assertEqual(data['error'] is None, code == 0)
        return data, err.getvalue()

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
        (repo / 'b.txt').write_text('base\n', encoding='utf-8')
        self.git(repo, 'add', 'a.txt', 'b.txt')
        self.git(repo, 'commit', '-q', '-m', 'base')
        return repo

    def head(self, repo):
        return self.git(repo, 'rev-parse', 'HEAD').stdout.strip()

    def run_plan(self, repo, steps, name='plan.json'):
        path = self.root / name
        path.write_text(json.dumps({'cwd': str(repo), 'steps': steps}), encoding='utf-8')
        return path

    def step(self, sid, **extra):
        step = {'step_id': sid, 'title': 'Task ' + sid, 'provider': 'fake',
                'brief': 'do ' + sid, 'allow': ['a.txt']}
        step.update(extra)
        return step


class RunJsonTests(JsonRunsTestBase):
    def test_positional_run_and_parallel_use_auto_state(self):
        plan = self.run_plan(self.repo(), [self.step('s1')])
        with patch.object(cli.tempfile, 'gettempdir', return_value=str(self.root)):
            for name, canonical in (('run', 'run'), ('parallel', 'run-parallel')):
                with self.subTest(name=name):
                    code, out, err = self.capture(cli.main, [name, str(plan), '-n', '--json'])
                    self.assertEqual(code, 0, err)
                    data = json.loads(out)
                    self.assertEqual(data['command'], canonical)
                    result = data['result']
                    self.assertRegex(result['run_id'], r'^r\d{14}-[0-9a-f]{4}$')
                    state = Path(result['state_path'])
                    self.assertEqual(state.parent, self.root)
                    self.assertFalse(state.exists())
        code, out, err = self.capture(cli.main, ['parallel', '--json'])
        self.assertEqual(code, 2, err)
        data = json.loads(out)
        self.assertEqual((data['command'], data['error']['code']), ('run-parallel', 'usage'))

    def test_positional_merge_clean_forward_same_options(self):
        state = self.root / 'state.json'
        for name, flag in (('merge', 'commit'), ('clean', 'force')):
            with self.subTest(name=name):
                handler = self.mock(api, name, return_value={'ok': True})
                self.invoke(name, state, '--step', 's1', '--json')
                handler.assert_called_once_with(state, approve=False, step_ids=['s1'],
                                                _require_preview=True, **{flag: False})

    def test_run_dry_run_data_and_secret_omission(self):
        repo = self.root
        plan = self.run_plan(repo, [self.step('s1', verify_cmd=['py', '-c', 'pass'],
                                             review=True, review_provider='claude',
                                             checkpoint=True,
                                             env={'API_TOKEN': 'private-token-value'})])
        state = self.root / 'state.json'
        data, _ = self.invoke('run', '--plan', plan, '--state', state,
                              '--run-id', 'rdry', '--dry-run', '--json')
        result = data['result']
        self.assertEqual((result['run_id'], result['dry_run'], result['status']),
                         ('rdry', True, 'dry_run'))
        self.assertEqual(result['state'], str(state.resolve()))
        step = result['steps'][0]
        self.assertEqual((step['step_id'], step['title'], step['provider'],
                          step['checkpoint'], step['review'], step['review_provider']),
                         ('s1', 'Task s1', 'fake', True, True, 'claude'))
        self.assertEqual(step['verify_cmd'], ['py', '-c', 'pass'])
        self.assertEqual(step['env_keys'], ['API_TOKEN'])
        self.assertNotIn('private-token-value', json.dumps(data))
        self.assertFalse(state.exists())

    def test_run_checkpoint_and_resume_text_json_interchangeable(self):
        repo = self.root
        plan = self.run_plan(repo, [self.step('s1', checkpoint=True), self.step('s2')])
        state = self.root / 'state.json'

        def finish(self_run, step, row):
            row.update(status='DONE', changed=['a.txt'], verify_rc=0,
                       review_status='pass', review_reply='REVIEW ' + step['step_id'])
            self_run.save()

        with patch.object(orch.Run, 'run_step', finish):
            data, _ = self.invoke('run', '--plan', plan, '--state', state,
                                  '--run-id', 'rcheck', '--json')
            result = data['result']
            self.assertEqual((result['status'], result['finished']), ('checkpoint', False))
            self.assertEqual([s['status'] for s in result['steps']], ['DONE', 'pending'])
            self.assertEqual(result['steps'][0]['changed'], ['a.txt'])
            self.assertEqual(result['steps'][0]['verify_outcome'], 'pass')
            self.assertEqual(result['steps'][0]['review_outcome'], 'pass')
            code, out, err = self.capture(
                cli.main, ['run', '--plan', str(plan), '--state', str(state)])
        self.assertEqual(code, 0, err)
        self.assertIn('ALL_DONE', out)
        saved = json.loads(state.read_text(encoding='utf-8'))
        self.assertTrue(saved['finished'])
        self.assertEqual(saved['stop_reason'], 'completed')

        state2 = self.root / 'state2.json'
        with patch.object(orch.Run, 'run_step', finish):
            data, _ = self.invoke('run', '--plan', plan, '--state', state2,
                                  '--run-id', 'rcheck2', '--json')
            self.assertEqual(data['result']['status'], 'checkpoint')
            code, out, err = self.capture(
                cli.main, ['run', '--plan', str(plan), '--state', str(state2), '--json'])
        self.assertEqual(code, 0, err)
        envelope = json.loads(out)
        self.assertEqual(envelope['result']['status'], 'completed')
        self.assertTrue(envelope['result']['finished'])

    def test_run_failure_full_detail_logs_and_code(self):
        repo = self.root
        plan = self.run_plan(repo, [self.step('s1')])
        state = self.root / 'state.json'
        detail = 'failure-' + ('é' * 4000)

        def fail(self_run, step, row):
            raise orch.RunError(detail, code=7)

        with patch.object(orch.Run, 'run_step', fail):
            data, err = self.invoke('run', '--plan', plan, '--state', state,
                                    '--run-id', 'rfail', '--json', code=7)
        result = data['result']
        self.assertEqual(data['error']['code'], 'run_error')
        self.assertEqual(data['error']['message'], detail)
        self.assertEqual(result['status'], 'failed')
        self.assertEqual(result['steps'][0]['error'], detail)
        self.assertEqual(result['steps'][0]['status'], 'FAILED')
        self.assertTrue(result['log'])
        self.assertTrue(result['output'])
        self.assertIn('failure-', err)

    def test_run_timeout_and_needs_input_include_approval_ids(self):
        repo = self.root
        plan = self.run_plan(repo, [self.step('s1')])
        state = self.root / 'state.json'

        def timeout(self_run, step, row):
            raise orch.RunError('s1 timeout after 1s', code=124)

        with patch.object(orch.Run, 'run_step', timeout):
            data, _ = self.invoke('run', '--plan', plan, '--state', state,
                                  '--run-id', 'rtime', '--json', code=124)
        self.assertEqual(data['error']['code'], 'timeout')

        state2 = self.root / 'state2.json'

        def waiting(self_run, step, row):
            store = rt.WorkerStore(None, 'rwait', 'w')
            store.write_state(dict(status=rt.RETRY_WITH_APPROVAL, attempt_id='a',
                                   started_at='2000'))
            store.append_event({'type': 'PERMISSION_DENIED', 'ts': '2001',
                                'data': {'req_id': 'p', 'request': {'tool_name': 'bash'}}})
            row.update(worker_id='w', attempt_id='a')
            raise orch.RunError('WAITING_INPUT w --attempt-id a --request-id p',
                                status='NEEDS_INPUT')

        with patch.object(orch.Run, 'run_step', waiting):
            data, _ = self.invoke('run', '--plan', plan, '--state', state2,
                                  '--run-id', 'rwait', '--json', code=1)
        self.assertEqual(data['error']['code'], 'waiting_for_approval')
        step = data['result']['steps'][0]
        self.assertEqual((step['worker_id'], step['attempt_id'], step['request_id']),
                         ('w', 'a', 'p'))
        self.assertEqual(step['pending']['request']['tool_name'], 'bash')

    def test_run_errors_and_lock_busy(self):
        repo = self.root
        plan = self.run_plan(repo, [self.step('s1')])
        state = self.root / 'state.json'
        data, _ = self.invoke('run', '--plan', self.root / 'missing.json',
                              '--state', state, '--json', code=2)
        self.assertEqual(data['error']['code'], 'invalid_request')

        self.mock(orch, 'file_lock',
                  side_effect=BlockingIOError(errno.EAGAIN, 'Lock busy', 'x'))
        data, _ = self.invoke('run', '--plan', plan, '--state', state,
                              '--run-id', 'rlock', '--json', code=2)
        self.assertEqual(data['error']['code'], 'os_error')
        self.assertIn('Lock busy', data['error']['message'])

        self.mock(orch, 'file_lock')
        with patch.object(orch.Run, 'run_step', side_effect=GitError('git boom')):
            data, _ = self.invoke('run', '--plan', plan, '--state', state,
                                  '--run-id', 'rgit', '--json', code=1)
        self.assertEqual(data['error']['code'], 'git_error')
        self.assertEqual(data['result']['steps'][0]['status'], 'FAILED')

        self.mock(orch, 'Run', side_effect=OSError('disk'))
        data, _ = self.invoke('run', '--plan', plan, '--state', state, '--json', code=2)
        self.assertEqual(data['error']['code'], 'os_error')
        self.mock(orch, 'Run', side_effect=ValueError('bad plan'))
        data, _ = self.invoke('run', '--plan', plan, '--state', state, '--json', code=2)
        self.assertEqual(data['error']['code'], 'invalid_request')

    def test_argument_errors_are_json(self):
        for argv in (['run', '--json'], ['run-parallel', '--json'],
                     ['merge', '--json'], ['clean', '--json']):
            with self.subTest(argv=argv):
                data, _ = self.invoke(*argv, code=2)
                self.assertEqual(data['error']['code'], 'usage')


    def test_verify_output_and_failure_redact_step_secrets(self):
        secret = 'super-secret-token'
        for failing in (False, True):
            with self.subTest(failing=failing):
                code = "; import sys; sys.exit(3)" if failing else ""
                plan = self.run_plan(
                    self.root,
                    [self.step('s1', env={'API_TOKEN': secret},
                               verify_cmd=[sys.executable, '-c',
                                           "print('%s')%s" % (secret, code)])],
                    'secret_plan_%s.json' % failing)
                state = self.root / ('secret_state_%s.json' % failing)

                def run_step(self_run, step, row):
                    self_run.verify_step(step, row)
                    row.update(status='DONE', changed=['a.txt'])
                    self_run.save()

                with patch.object(orch.Run, 'run_step', run_step):
                    data, err = self.invoke(
                        'run', '--plan', plan, '--state', state,
                        '--run-id', 'rsec%s' % failing, '--json',
                        code=1 if failing else 0)
                self.assertNotIn(secret, json.dumps(data) + err)
                self.assertIn('[REDACTED]', json.dumps(data))
                self.assertIn('[REDACTED]', data['result']['steps'][0]['verify_output'])

    def test_verify_output_redacts_secret_across_newline_styles(self):
        secret = 'line-one\r\nline-two\r\nline-three'
        plan = self.run_plan(
            self.root,
            [self.step('s1', env={'PRIVATE_KEY': secret},
                       verify_cmd=[sys.executable, '-c',
                                   "import os, sys; "
                                   "sys.stdout.write(os.environ['PRIVATE_KEY']); "
                                   "sys.exit(3)"])],
            'crlf_plan.json')
        state = self.root / 'crlf_state.json'

        def run_step(self_run, step, row):
            self_run.verify_step(step, row)
            row.update(status='DONE', changed=['a.txt'])
            self_run.save()

        with patch.object(orch.Run, 'run_step', run_step):
            data, err = self.invoke('run', '--plan', plan, '--state', state,
                                    '--run-id', 'rcrlf', '--json', code=1)
        combined = json.dumps(data) + err
        self.assertNotIn('line-one\nline-two', combined)
        self.assertNotIn('line-one\r\nline-two', combined)
        self.assertNotIn('line-two', combined)
        self.assertIn('[REDACTED]', data['result']['steps'][0]['verify_output'])
        self.assertIn('[REDACTED]', data['error']['message'])
        self.assertIn('[REDACTED]', err)

    def test_json_and_text_exit_codes_match_for_invalid_run_id(self):
        repo = self.root
        plan = self.run_plan(repo, [self.step('s1')])
        for dry in (False, True):
            with self.subTest(dry=dry):
                extra = ['--dry-run'] if dry else []
                code_text, _, _ = self.capture(
                    cli.main, ['run', '--plan', str(plan), '--state',
                               str(self.root / ('text_run_%s.json' % dry)),
                               '--run-id', 'feature/foo', *extra])
                code_json, out_json, _ = self.capture(
                    cli.main, ['run', '--plan', str(plan), '--state',
                               str(self.root / ('json_run_%s.json' % dry)),
                               '--run-id', 'feature/foo', *extra, '--json'])
                self.assertEqual(code_json, code_text)
                self.assertEqual(code_json, 0 if dry else 1)
                self.assertEqual(json.loads(out_json)['exit_code'], code_json)


class ParallelJsonTests(JsonRunsTestBase):
    def test_parallel_dry_run_data(self):
        repo = self.repo()
        plan = self.run_plan(repo, [self.step('s1', allow=['a.txt'],
                                             verify_cmd=['py', '-c', 'pass']),
                                    self.step('s2', allow=[])], 'parallel.json')
        state = self.root / 'pstate.json'
        data, _ = self.invoke('run-parallel', '--plan', plan, '--state', state,
                              '--run-id', 'rp', '--max-parallel', '2', '--dry-run', '--json')
        result = data['result']
        self.assertEqual((result['run_id'], result['dry_run'], result['max_parallel']),
                         ('rp', True, 2))
        self.assertEqual(result['base_sha'], self.head(repo))
        steps = {s['step_id']: s for s in result['steps']}
        self.assertEqual(steps['s1']['branch'], 'liteorche/rp/s1')
        self.assertEqual(steps['s2']['allow'], [])
        self.assertEqual(steps['s1']['title'], 'Task s1')
        self.assertEqual(steps['s1']['verify_cmd'], ['py', '-c', 'pass'])
        self.assertFalse(state.exists())

    def test_parallel_success_partial_and_approval(self):
        repo = self.repo()
        plan = self.run_plan(repo, [self.step('s1', allow=['a.txt']),
                                    self.step('s2', allow=[])], 'parallel.json')
        state = self.root / 'pstate.json'

        def done(run, timeout=None, *, out=None, emit=None):
            for sid, row in run.state['steps'].items():
                row.update(status='DONE', worker_id='w' + sid, attempt_id='a' + sid)
            run.state['prediction'] = {'worktrees': {
                's1': {'changed_files': ['a.txt'], 'branch': 'b1', 'path': '/p1'},
                's2': {'changed_files': [], 'branch': 'b2', 'path': '/p2'}}}
            run.last_output = 'PARALLEL OK'
            return 0

        with patch.object(orch.ParallelRun, 'execute', done):
            data, _ = self.invoke('run-parallel', '--plan', plan, '--state', state,
                                  '--run-id', 'rpok', '--json')
        result = data['result']
        self.assertEqual(result['status'], 'completed')
        self.assertEqual(result['steps'][0]['changed_files'], ['a.txt'])
        self.assertEqual(result['steps'][0]['worker_id'], 'ws1')
        self.assertEqual(result['steps'][0]['title'], 'Task s1')
        self.assertEqual(result['steps'][0]['logs']['state'].endswith('state.json'), True)

        state2 = self.root / 'pstate2.json'

        def partial(run, timeout=None, *, out=None, emit=None):
            run.state['steps']['s1'].update(status='DONE', worker_id='w1')
            run.state['steps']['s2'].update(status='FAILED', worker_id='w2',
                                            error='short')
            run._step_errors['s2'] = 'full-' + 'x' * 4000
            return 1

        with patch.object(orch.ParallelRun, 'execute', partial):
            data, _ = self.invoke('run-parallel', '--plan', plan, '--state', state2,
                                  '--run-id', 'rpfail', '--json', code=1)
        self.assertEqual(data['result']['status'], 'failed')
        self.assertEqual([s['status'] for s in data['result']['steps']], ['DONE', 'FAILED'])
        self.assertEqual(data['result']['steps'][1]['error'], 'full-' + 'x' * 4000)

        state3 = self.root / 'pstate3.json'

        def waiting(run, timeout=None, *, out=None, emit=None):
            store = rt.WorkerStore(None, 'rpwait', 'w1')
            store.write_state(dict(status=rt.WAITING_PERMISSION, attempt_id='a1',
                                   permission_request_id='p1'))
            lock = orch.acquire_lock(store.lock_path)
            self.addCleanup(lock.close)
            store.write_permission_request('p1', {'tool_name': 'bash'})
            run.state['steps']['s1'].update(status='NEEDS_INPUT', worker_id='w1',
                                            attempt_id='a1', error='WAITING')
            run.state['steps']['s2'].update(status='pending')
            return 1

        with patch.object(orch.ParallelRun, 'execute', waiting):
            data, _ = self.invoke('run-parallel', '--plan', plan, '--state', state3,
                                  '--run-id', 'rpwait', '--json', code=1)
        self.assertEqual(data['error']['code'], 'waiting_for_approval')
        step = data['result']['steps'][0]
        self.assertEqual((step['worker_id'], step['attempt_id'], step['request_id']),
                         ('w1', 'a1', 'p1'))

    def test_parallel_bad_plan_giterror_lock_and_timeout(self):
        repo = self.repo()
        state = self.root / 'pstate.json'
        data, _ = self.invoke('run-parallel', '--plan', self.root / 'missing.json',
                              '--state', state, '--json', code=2)
        self.assertEqual(data['error']['code'], 'invalid_request')

        plan = self.run_plan(repo, [self.step('s1', allow=['a.txt'])], 'parallel.json')
        self.mock(parallel_run, '_parallel_lock', side_effect=OSError('Lock busy'))
        data, _ = self.invoke('run-parallel', '--plan', plan, '--state', state,
                              '--json', code=2)
        self.assertEqual(data['error']['code'], 'os_error')
        self.mock(parallel_run, '_parallel_lock')

        with patch.object(orch.ParallelRun, 'execute', side_effect=GitError('git boom')):
            data, _ = self.invoke('run-parallel', '--plan', plan, '--state', state,
                                  '--run-id', 'rpgit', '--json', code=1)
        self.assertEqual(data['error']['code'], 'git_error')

        def timeout(run, timeout=None, *, out=None, emit=None):
            run.failure_detail = 'Timeout'
            return 124

        with patch.object(orch.ParallelRun, 'execute', timeout):
            data, _ = self.invoke('run-parallel', '--plan', plan, '--state', state,
                                  '--run-id', 'rpto', '--json', code=124)
        self.assertEqual((data['error']['code'], data['result']['status']),
                         ('timeout', 'timeout'))


    def test_parallel_failure_without_prediction_is_not_completed(self):
        repo = self.repo()
        plan = self.run_plan(repo, [self.step('s1', allow=['a.txt'])], 'pstatus.json')

        def done_then_fail(run, timeout=None, *, out=None, emit=None):
            for row in run.state['steps'].values():
                row.update(status='DONE')
            run.state['prediction'] = None
            return 1

        with patch.object(orch.ParallelRun, 'execute', done_then_fail):
            data, _ = self.invoke('run-parallel', '--plan', plan,
                                  '--state', self.root / 'pstatus1.json',
                                  '--run-id', 'rpnone', '--json', code=1)
        self.assertEqual(data['result']['status'], 'failed')

        def done_then_giterror(run, timeout=None, *, out=None, emit=None):
            for row in run.state['steps'].values():
                row.update(status='DONE')
            run.state['prediction'] = None
            raise GitError('git boom')

        with patch.object(orch.ParallelRun, 'execute', done_then_giterror):
            data, _ = self.invoke('run-parallel', '--plan', plan,
                                  '--state', self.root / 'pstatus2.json',
                                  '--run-id', 'rpgit2', '--json', code=1)
        self.assertEqual(data['error']['code'], 'git_error')
        self.assertEqual(data['result']['status'], 'failed')

    def test_setup_failure_redacts_step_secrets_in_json_and_stderr(self):
        repo = self.repo()
        secret = 'super-secret-token'
        setup = [sys.executable, '-c',
                 "import os, sys; print(os.environ['API_TOKEN']); sys.exit(2)"]
        plan = self.run_plan(
            repo, [self.step('s1', allow=['a.txt'], env={'API_TOKEN': secret},
                             setup_cmd=setup)], 'psecret.json')
        state = self.root / 'psecret_state.json'
        data, err = self.invoke('run-parallel', '--plan', plan, '--state', state,
                                '--run-id', 'rpsec', '--json', code=1)
        self.assertNotIn(secret, json.dumps(data) + err)
        self.assertIn('[REDACTED]', json.dumps(data))
        self.assertIn('[REDACTED]', data['result']['steps'][0]['error'])

    def test_text_setup_failure_truncated_secret_redacted_on_json_resume(self):
        repo = self.repo()
        secret = 'super-secret-token-' + 'Q' * 400
        setup = [sys.executable, '-c',
                 "import os, sys; print('y' * 20 + os.environ['API_TOKEN']); sys.exit(2)"]
        plan = self.run_plan(
            repo, [self.step('s1', allow=['a.txt'], env={'API_TOKEN': secret},
                             setup_cmd=setup, timeout=30)], 'ptext.json')
        state = self.root / 'ptext_state.json'
        code, _, _ = self.capture(
            cli.main, ['run-parallel', '--plan', str(plan), '--state', str(state),
                       '--run-id', 'rptext'])
        self.assertEqual(code, 1)
        saved = json.loads(state.read_text(encoding='utf-8'))
        self.assertEqual(len(saved['steps']['s1']['error']), 300)
        data, err = self.invoke(
            'run-parallel', '--plan', plan, '--state', state,
            '--run-id', 'rptext', '--json', code=1)
        combined = json.dumps(data) + err
        self.assertNotIn(secret[:30], combined)
        self.assertNotIn(secret[:30], data['result']['output'])
        self.assertNotIn(secret[:30], err)
        self.assertIn('[REDACTED]', data['result']['output'])
        self.assertIn('[REDACTED]', err)

    def test_line_shortened_reply_summary_redacted_on_json_resume(self):
        repo = self.repo()
        secret = ('-----BEGIN KEY-----\nTOPSECRET_MIDDLE_LINE_999\n'
                  '-----END KEY-----')
        reply = '\n'.join([
            'ID: s1', 'Status: done', 'Verification: pass', 'Changed: a.txt',
            'Checks: ok', 'Notes: none', '-----BEGIN KEY-----',
            'TOPSECRET_MIDDLE_LINE_999', '-----END KEY-----'])
        plan = self.run_plan(
            repo, [self.step('s1', allow=['a.txt'],
                             env={'PRIVATE_KEY': secret})], 'lines_plan.json')
        state = self.root / 'lines_state.json'

        def prepare(store, attempt, prompt, spec, session=None, retry_of=None,
                    sandbox=None, **kwargs):
            return {'run_id': store.run_id, 'worker_id': store.worker_id,
                    'attempt_id': attempt, 'spec': dict(spec, read_only=False),
                    'provider_name': 'fake', 'model': None, 'adapter': 'x:y',
                    'cmd': [], 'cwd': str(repo), 'prompt': prompt,
                    'live_permission': False, 'retry_of': retry_of,
                    'store_root': str(store.root), 'usage_root': str(store.root),
                    'profile_home': None}

        def launch(exe, script, path, store, env=None, ready_timeout=10.0):
            data = json.loads(Path(path).read_text(encoding='utf-8'))
            store.write_state(dict(status=rt.COMPLETED,
                                   attempt_id=data['attempt_id'],
                                   last_message=reply))

        self.mock(orch, 'prepare_launch', side_effect=prepare)
        self.mock(orch, 'launch_detached_supervisor', side_effect=launch)
        code, _, _ = self.capture(
            cli.main, ['run-parallel', '--plan', str(plan), '--state', str(state),
                       '--run-id', 'rplines'])
        self.assertEqual(code, 0)
        saved = json.loads(state.read_text(encoding='utf-8'))
        self.assertLess(len(saved['steps']['s1']['reply_summary']), 800)
        self.assertIn('TOPSECRET_MIDDLE_LINE_999',
                      saved['steps']['s1']['reply_summary'])
        self.assertNotIn('-----END KEY-----',
                         saved['steps']['s1']['reply_summary'])
        data, err = self.invoke(
            'run-parallel', '--plan', plan, '--state', state,
            '--run-id', 'rplines', '--json', code=0)
        combined = json.dumps(data) + err
        summary = data['result']['steps'][0]['reply_summary']
        self.assertNotIn('TOPSECRET_MIDDLE_LINE_999', combined)
        self.assertNotIn('-----BEGIN KEY-----', combined)
        self.assertIn('[REDACTED]', summary)

    def test_conflict_step_names_stay_readable_with_common_word_secret(self):
        repo = self.repo()
        plan = self.run_plan(
            repo, [self.step('add-tests', allow=['a.txt'],
                             env={'API_KEY': 'test'}),
                   self.step('B', allow=['a.txt'], env={'API_KEY': 'test'})],
            'conflict_names.json')
        state = self.root / 'conflict_names_state.json'

        def conflict(run, timeout=None, *, out=None, emit=None):
            for row in run.state['steps'].values():
                row.update(status='DONE')
            run.state['prediction'] = {
                'method': 'merge-tree', 'base_sha': run.base_sha,
                'has_conflicts': True,
                'conflicts': [{'steps': ['add-tests', 'B'], 'files': ['a.txt'],
                               'detail': 'Three-way merge conflict.'}],
                'worktrees': {
                    'add-tests': {'tree_sha': 'abc', 'changed_files': ['a.txt'],
                                  'branch': 'liteorche/rpc/add-tests',
                                  'path': '/tmp/add-tests'},
                    'B': {'tree_sha': 'def', 'changed_files': ['a.txt'],
                          'branch': 'liteorche/rpc/B', 'path': '/tmp/B'}}}
            run.state['worktrees'] = [
                {'step_id': 'add-tests', 'branch': 'liteorche/rpc/add-tests',
                 'path': '/tmp/add-tests', 'base_sha': run.base_sha},
                {'step_id': 'B', 'branch': 'liteorche/rpc/B',
                 'path': '/tmp/B', 'base_sha': run.base_sha}]
            run.last_output = 'conflicts'
            return 1

        with patch.object(orch.ParallelRun, 'execute', conflict):
            data, _ = self.invoke(
                'run-parallel', '--plan', plan, '--state', state,
                '--run-id', 'rpc', '--json', code=1)
        result = data['result']
        self.assertEqual(result['conflicts'][0]['steps'], ['add-tests', 'B'])
        self.assertEqual(result['prediction']['conflicts'][0]['steps'],
                         ['add-tests', 'B'])
        self.assertEqual([s['step_id'] for s in result['steps']],
                         ['add-tests', 'B'])
        self.assertEqual([s['title'] for s in result['steps']],
                         ['Task add-tests', 'Task B'])
        self.assertEqual([w['step_id'] for w in result['worktrees']],
                         ['add-tests', 'B'])

    def test_json_and_text_exit_codes_match_for_invalid_run_id(self):
        repo = self.repo()
        plan = self.run_plan(repo, [self.step('s1', allow=['a.txt'])], 'pids.json')
        for dry in (False, True):
            with self.subTest(dry=dry):
                extra = ['--dry-run'] if dry else []
                code_text, _, _ = self.capture(
                    cli.main, ['run-parallel', '--plan', str(plan), '--state',
                               str(self.root / ('ptext_%s.json' % dry)),
                               '--run-id', 'feature/text', *extra])
                code_json, out_json, _ = self.capture(
                    cli.main, ['run-parallel', '--plan', str(plan), '--state',
                               str(self.root / ('pjson_%s.json' % dry)),
                               '--run-id', 'feature/json', *extra, '--json'])
                self.assertEqual(code_json, code_text)
                self.assertEqual(code_json, 0 if dry else 1)
                self.assertEqual(json.loads(out_json)['exit_code'], code_json)


class MergeCleanJsonTests(JsonRunsTestBase):
    def predicted(self, repo, files, run_id='run-1'):
        base = self.head(repo)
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
        return state, worktrees

    def state_file(self, state, name='state.json'):
        path = self.root / name
        path.write_text(json.dumps(state), encoding='utf-8')
        return path

    def test_merge_dry_run_approve_commit_and_conflicts(self):
        repo = self.repo()
        state, _ = self.predicted(repo, {'s1': {'a.txt': 'one\n'}})
        path = self.state_file(state)
        data, _ = self.invoke('merge', '--state', path, '--json')
        result = data['result']
        self.assertEqual((result['approved'], result['applied']), (False, False))
        self.assertEqual(result['worktrees'][0]['outcome'], 'dry_run')
        self.assertIn('a.txt', result['paths'])
        self.assertEqual(result['conflicts'], [])

        data, _ = self.invoke('merge', '--state', path, '--approve', '--commit', '--json')
        result = data['result']
        self.assertTrue(result['applied'])
        self.assertEqual(result['merged_steps'], ['s1'])
        self.assertEqual(result['worktrees'][0]['outcome'], 'merged')
        self.assertEqual(result['commits'], [result['commit_sha']])
        self.assertEqual((repo / 'a.txt').read_text(), 'one\n')

        repo2 = self.root / 'repo2'
        repo2.mkdir()
        self.git(repo2, 'init', '-q')
        self.git(repo2, 'config', 'user.email', 'test@example.invalid')
        self.git(repo2, 'config', 'user.name', 'Test')
        (repo2 / 'shared.txt').write_text('line1\nline2\nline3\n', encoding='utf-8')
        self.git(repo2, 'add', 'shared.txt')
        self.git(repo2, 'commit', '-q', '-m', 'base')
        state2, _ = self.predicted(repo2, {
            's1': {'shared.txt': 'line1\nLEFT\nline3\n'},
            's2': {'shared.txt': 'line1\nRIGHT\nline3\n'}}, 'run-2')
        path2 = self.state_file(state2, 'state2.json')
        data, _ = self.invoke('merge', '--state', path2, '--approve', '--json', code=2)
        result = data['result']
        files = [f for c in result['conflicts'] for f in c['files']]
        self.assertIn('shared.txt', files)
        self.assertTrue(result['refusals'])
        self.assertEqual({w['outcome'] for w in result['worktrees']}, {'refused'})

    def test_clean_dry_run_partial_and_resume(self):
        repo = self.repo()
        state, worktrees = self.predicted(repo, {'s1': {}, 's2': {'a.txt': 'one\n'}},
                                          'run-3')
        path = self.state_file(state)
        data, _ = self.invoke('clean', '--state', path, '--json')
        result = data['result']
        self.assertFalse(result['approved'])
        self.assertEqual({w['outcome'] for w in result['worktrees']}, {'dry_run'})
        self.assertTrue(Path(worktrees[0]['path']).exists())

        data, _ = self.invoke('clean', '--state', path, '--approve', '--json', code=2)
        result = data['result']
        self.assertTrue(result['refusals'])
        self.assertEqual(result['cleaned_steps'], [])
        self.assertEqual(result['worktrees'][0]['outcome'], 'refused')
        self.assertIn('Unmerged', result['refusals'][0]['reason'])

        state2, worktrees2 = self.predicted(repo, {'s1': {}, 's2': {}}, 'run-4')
        path2 = self.state_file(state2, 'state2.json')
        self.invoke('clean', '--state', path2, '--json')
        original = wt._git

        def fail_second(root, *args, **kwargs):
            if args[:2] == ('worktree', 'remove') and args[-1] == worktrees2[1]['path']:
                raise wt.WorktreeError('interrupted')
            return original(root, *args, **kwargs)

        with patch.object(wt, '_git', side_effect=fail_second):
            data, _ = self.invoke('clean', '--state', path2, '--approve', '--json', code=2)
        result = data['result']
        self.assertEqual(result['cleaned_steps'], ['s1'])
        self.assertTrue(result['partial'])
        outcomes = {w['step_id']: w['outcome'] for w in result['worktrees']}
        self.assertEqual(outcomes, {'s1': 'cleaned', 's2': 'refused'})
        self.assertEqual(json.loads(path2.read_text())['cleaned_steps'], ['s1'])

        self.invoke('clean', '--state', path2, '--json')
        data, _ = self.invoke('clean', '--state', path2, '--approve', '--json')
        self.assertEqual(data['result']['cleaned_steps'], ['s2'])
        self.assertFalse(Path(worktrees2[1]['path']).exists())

    def test_merge_clean_errors_are_json(self):
        state = self.root / 'missing.json'
        for command in ('merge', 'clean'):
            with self.subTest(command=command):
                data, _ = self.invoke(command, '--state', state, '--json', code=2)
                self.assertEqual(data['error']['code'], 'invalid_request')
        self.mock(parallel_run, '_parallel_lock', side_effect=OSError('Lock busy'))
        data, _ = self.invoke('merge', '--state', state, '--json', code=2)
        self.assertEqual(data['error']['code'], 'os_error')
        self.mock(parallel_run, '_parallel_lock')

    def test_json_and_text_exit_codes_match(self):
        repo = self.repo()
        state, _ = self.predicted(repo, {'s1': {'a.txt': 'one\n'}})
        path = self.state_file(state)
        bad = self.root / 'bad_state.json'
        bad.write_text('{', encoding='utf-8')
        cases = [
            ('dry_run', ['--state', str(path)], 0),
            ('missing_state', ['--state', str(self.root / 'missing_state.json')], 2),
            ('bad_state', ['--state', str(bad)], 2),
            ('unknown_step', ['--state', str(path), '--step', 'missing'], 2),
        ]
        for command in ('merge', 'clean'):
            for name, args, expected in cases:
                with self.subTest(command=command, case=name):
                    code_text, _, _ = self.capture(cli.main, [command, *args])
                    code_json, out_json, _ = self.capture(
                        cli.main, [command, *args, '--json'])
                    self.assertEqual(code_text, expected)
                    self.assertEqual(code_json, code_text)
                    self.assertEqual(json.loads(out_json)['exit_code'], code_json)

    def test_api_functions_return_dicts_without_output(self):
        repo = self.repo()
        plan = self.run_plan(repo, [self.step('s1')], 'api_plan.json')
        out, err = StringIO(), StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            result = api.run(plan, self.root / 'api_state.json', 'rapi', dry_run=True)
        self.assertEqual(result['run_id'], 'rapi')
        self.assertEqual((out.getvalue(), err.getvalue()), ('', ''))
        state, _ = self.predicted(repo, {'s1': {'a.txt': 'api\n'}}, 'run-api')
        path = self.state_file(state, 'api_merge.json')
        with redirect_stdout(out), redirect_stderr(err):
            merged = api.merge(path)
        self.assertEqual(merged['worktrees'][0]['outcome'], 'dry_run')
        self.assertEqual((out.getvalue(), err.getvalue()), ('', ''))


    def test_clean_separates_this_call_from_earlier_cleaned(self):
        repo = self.repo()
        state, _ = self.predicted(repo, {'s1': {}, 's2': {'a.txt': 'one\n'}},
                                  'run-clean-prior')
        state['cleaned_steps'] = ['s1']
        path = self.state_file(state, 'clean_prior.json')
        data, _ = self.invoke('clean', '--state', path, '--json')
        result = data['result']
        self.assertEqual(result['cleaned_steps'], [])
        self.assertFalse(result['cleaned'])
        self.assertFalse(result['partial'])
        self.assertEqual(result['already_cleaned_steps'], ['s1'])
        self.assertEqual([w['step_id'] for w in result['worktrees']], ['s2'])
        self.assertEqual(result['worktrees'][0]['outcome'], 'dry_run')

        data, _ = self.invoke('clean', '--state', path, '--step', 's2',
                              '--approve', '--json', code=2)
        result = data['result']
        self.assertEqual(result['cleaned_steps'], [])
        self.assertFalse(result['cleaned'])
        self.assertFalse(result['partial'])
        self.assertEqual(result['already_cleaned_steps'], ['s1'])
        self.assertTrue(result['refusals'])

        state2, worktrees2 = self.predicted(
            repo, {'s1': {}, 's2': {}, 's3': {}}, 'run-clean-partial-prior')
        state2['cleaned_steps'] = ['s1']
        path2 = self.state_file(state2, 'clean_partial_prior.json')
        self.invoke('clean', '--state', path2, '--json')
        original = wt._git

        def fail_third(root, *args, **kwargs):
            if args[:2] == ('worktree', 'remove') and args[-1] == worktrees2[2]['path']:
                raise wt.WorktreeError('interrupted')
            return original(root, *args, **kwargs)

        with patch.object(wt, '_git', side_effect=fail_third):
            data, _ = self.invoke('clean', '--state', path2, '--approve',
                                  '--json', code=2)
        result = data['result']
        self.assertEqual(result['cleaned_steps'], ['s2'])
        self.assertEqual(result['already_cleaned_steps'], ['s1'])
        self.assertTrue(result['partial'])
        self.assertEqual(result['all_cleaned_steps'], ['s1', 's2'])
        self.assertEqual(json.loads(path2.read_text())['cleaned_steps'], ['s1', 's2'])

    def test_merge_failure_separates_calls_reports_drift_and_filters_steps(self):
        repo = self.repo()
        state, worktrees = self.predicted(
            repo, {'s1': {'a.txt': 'one\n'}, 's2': {'b.txt': 'two\n'}, 's3': {}},
            'run-merge-fail')
        path = self.state_file(state, 'merge_fail.json')
        self.invoke('merge', '--state', path, '--step', 's1', '--json')
        data, _ = self.invoke('merge', '--state', path, '--step', 's1',
                              '--approve', '--json')
        self.assertEqual(data['result']['merged_steps'], ['s1'])
        self.assertEqual(data['result']['already_merged_steps'], [])

        (Path(worktrees[1]['path']) / 'b.txt').write_text('drifted\n', encoding='utf-8')
        self.invoke('merge', '--state', path, '--step', 's2', '--json')
        data, _ = self.invoke('merge', '--state', path, '--step', 's2',
                              '--approve', '--json', code=2)
        result = data['result']
        self.assertEqual(result['drift'], ['s2'])
        self.assertEqual(result['merged_steps'], [])
        self.assertEqual(result['already_merged_steps'], ['s1'])
        self.assertFalse(result['applied'])
        self.assertEqual([w['step_id'] for w in result['worktrees']], ['s2'])
        self.assertEqual([p['step_id'] for p in result['plan']], ['s2'])
        self.assertEqual(result['worktrees'][0]['outcome'], 'refused')
        self.assertTrue(result['refusals'])

    def test_merge_verify_failure_returns_full_redacted_output_without_text_log(self):
        repo = self.repo()
        state, _ = self.predicted(repo, {'s1': {'a.txt': 'one\n'}})
        state['merge_verify_cmd'] = ['check']
        path = self.state_file(state)
        self.invoke('merge', '--state', path, '--json')
        secret = 'fake-merge-token'
        output = 'check failed: ' + secret + '\n' + 'x' * 500 + ' end of output'
        with patch.dict(os.environ, API_TOKEN=secret), \
                patch.object(orch, 'run_verify', return_value=(7, output)):
            data, err = self.invoke('merge', '--state', path, '--approve', '--json', code=1)
        self.assertFalse(list(self.root.glob('*.log')))
        self.assertNotIn(secret, json.dumps(data) + err)
        self.assertEqual(data['result']['merge_verify_output'], output.replace(secret, '[REDACTED]'))
        self.assertIn('check failed: [REDACTED]', data['error']['message'])
        self.assertNotIn('end of output', data['error']['message'])

    def test_merge_verification_timeout_reports_applied_steps_without_committing(self):
        repo = self.repo()
        state, _ = self.predicted(repo, {'s1': {'a.txt': 'one\n'}})
        state['merge_verify_cmd'] = [sys.executable, '-c', 'import time; time.sleep(10)']
        state['merge_verify_timeout'] = 1
        path = self.state_file(state)
        data, _ = self.invoke('merge', '--state', path, '--json')
        self.assertEqual(data['result']['merge_verify_cmd'], state['merge_verify_cmd'])
        self.assertNotIn('merge_verify_rc', data['result'])
        data, _ = self.invoke('merge', '--state', path, '--approve', '--commit', '--json', code=124)
        self.assertEqual(data['error']['code'], 'timeout')
        self.assertIn('Next:', data['error']['message'])
        result = data['result']
        self.assertTrue(result['applied'])
        self.assertEqual(result['merged_steps'], ['s1'])
        self.assertEqual(result['commits'], [])
        self.assertEqual(result['merge_verify_rc'], 124)
        self.assertFalse(result['merge_verified'])
        self.assertEqual(self.head(repo), state['base_sha'])
        self.assertEqual((repo / 'a.txt').read_text(), 'one\n')
        saved = json.loads(path.read_text(encoding='utf-8'))
        self.assertEqual(saved['merge_verify_rc'], 124)
        self.assertEqual(saved['merged_steps'], ['s1'])

    def test_merge_commit_failure_reports_this_call_merged(self):
        repo = self.repo()
        state, _ = self.predicted(repo, {'s1': {'a.txt': 'one\n'}},
                                  'run-commit-fail')
        path = self.state_file(state, 'commit_fail.json')
        self.invoke('merge', '--state', path, '--json')
        original = wt._git

        def fail_commit(root, *args, **kwargs):
            if args[:1] == ('commit',):
                raise wt.WorktreeError('commit rejected')
            return original(root, *args, **kwargs)

        with patch.object(wt, '_git', side_effect=fail_commit):
            data, _ = self.invoke('merge', '--state', path, '--approve',
                                  '--commit', '--json', code=2)
        result = data['result']
        self.assertTrue(result['applied'])
        self.assertEqual(result['merged_steps'], ['s1'])
        self.assertEqual(result['already_merged_steps'], [])
        self.assertEqual(result['worktrees'][0]['outcome'], 'merged')
        self.assertIn('commit rejected', data['error']['message'])


    def test_merge_preview_conflicts_match_fresh_prediction(self):
        repo = self.repo()
        state, worktrees = self.predicted(repo, {'s1': {}, 's2': {}}, 'run-fresh')
        self.assertFalse(state['prediction']['has_conflicts'])
        for info, text in zip(worktrees, ('one\n', 'two\n')):
            (Path(info['path']) / 'a.txt').write_text(text, encoding='utf-8')
        path = self.state_file(state, 'fresh_conflict.json')
        data, _ = self.invoke('merge', '--state', path, '--json')
        result = data['result']
        self.assertTrue(result['has_conflicts'])
        self.assertTrue(result['conflicts'])
        files = sorted({name for item in result['conflicts'] for name in item['files']})
        self.assertEqual(result['conflict_files'], files)
        self.assertIn('a.txt', result['conflict_files'])
        api_result = api.merge(path)
        self.assertTrue(api_result['has_conflicts'])
        self.assertEqual(api_result['conflicts'], result['conflicts'])
        self.assertEqual(api_result['conflict_files'], files)

    def test_clean_unknown_and_empty_step_ids_select_only_requested(self):
        repo = self.repo()
        state, worktrees = self.predicted(repo, {'s1': {}, 's2': {}}, 'run-clean-select')
        path = self.state_file(state, 'clean_select.json')
        with self.assertRaises(api.LiteOrcheError) as ctx:
            api.clean(path, step_ids=['missing'])
        self.assertEqual(ctx.exception.exit_code, 2)
        self.assertEqual(ctx.exception.result['worktrees'], [])
        self.assertTrue(all(Path(item['path']).exists() for item in worktrees))
        result = api.clean(path, step_ids=[])
        self.assertEqual(result['worktrees'], [])
        self.assertEqual(result['targets'], [])
        self.assertFalse(result['cleaned'])
        result = api.clean(path, step_ids=['s1'])
        self.assertEqual([item['step_id'] for item in result['worktrees']], ['s1'])
        self.assertTrue(all(Path(item['path']).exists() for item in worktrees))


class FinalReviewRunRegressionTests(JsonRunsTestBase):
    def test_run_result_keeps_phase_workers_and_attempts(self):
        repo = self.repo()
        plan = self.run_plan(repo, [self.step('s1', review=True, review_provider='claude')],
                             'phase_plan.json')
        state = self.root / 'phase_state.json'
        run_obj = orch.Run(plan, state, 'rphase')
        row = run_obj.state['steps']['s1']
        seen = {}

        def fake_prepare(store, attempt, prompt, spec, session=None, retry_of=None,
                         sandbox=None, **kwargs):
            return {'run_id': store.run_id, 'worker_id': store.worker_id,
                    'attempt_id': attempt, 'spec': {'read_only': False,
                                                    'step_id': spec.get('step_id')},
                    'provider_name': 'fake', 'model': None, 'adapter': 'x:y', 'cmd': [],
                    'cwd': str(repo), 'prompt': prompt, 'live_permission': False,
                    'retry_of': retry_of, 'store_root': str(store.root),
                    'usage_root': str(store.root), 'profile_home': None}

        def fake_start(store, data, env=None):
            store.write_state(dict(status=rt.RUNNING, attempt_id=data['attempt_id']))

        with patch.object(orch, 'prepare_launch', side_effect=fake_prepare), \
             patch.object(orch, 'start', side_effect=fake_start):
            for phase, key in (('impl', 'agent_id'), ('review', 'review_agent_id'),
                               ('fix', 'fix_agent_id'), ('rereview', 'rereview_agent_id')):
                before = row.get('worker_id')
                orch.dispatch('rphase', {'step_id': 's1', 'provider': 'fake',
                                         'cwd': str(repo)}, 'p', row, run_obj.save,
                              key=key, phase=phase)
                seen[phase] = (row['worker_id'], row['attempt_id'],
                               row[phase + '_worker_id'], row[phase + '_attempt_id'])
                if phase != 'impl':
                    self.assertNotEqual(row['worker_id'], before)
        self.assertEqual(len({value[0] for value in seen.values()}), 4)
        for phase, (worker, attempt, pworker, pattempt) in seen.items():
            self.assertEqual((worker, attempt), (pworker, pattempt))
        result = api._run_result(run_obj)
        workers = {item['role']: item for item in result['steps'][0]['workers']}
        self.assertEqual(set(workers), {'impl', 'review', 'fix', 'rereview'})
        for phase, (worker, attempt, _, _) in seen.items():
            self.assertEqual(workers[phase]['worker_id'], worker)
            self.assertEqual(workers[phase]['attempt_id'], attempt)
            self.assertIn(worker, workers[phase]['logs']['dir'])

    def test_v032_run_state_still_loads_and_reports_legacy_workers(self):
        import hashlib
        repo = self.repo()
        plan = self.run_plan(repo, [self.step('s1', review=True, review_provider='claude')],
                             'old_plan.json')
        digest = hashlib.sha256(plan.read_bytes()).hexdigest()
        old_row = {
            'status': 'DONE', 'phase': 'done', 'agent_id': 'wimpl',
            'worker_id': 'wreview', 'attempt_id': 'areview', 'labels': {},
            'changed': [], 'fix_changed': [], 'tests_changed': [], 'check_rc': 0,
            'verify_rc': 0, 'review_status': 'pass', 'review_agent_id': 'wreview',
            'review_done': True, 'review_reply': 'r', 'fix_agent_id': '',
            'fix_done': False, 'rereview_agent_id': '', 'rereview_done': False,
            'rereview_reply': '', 'archived': False, 'error': '',
        }
        old_state = {
            'run_id': 'rold', 'plan_sha256': digest, 'started_at': '2000',
            'snapshots': {}, 'fix_snapshots': {}, 'review_snapshots': {},
            'steps': {'s1': old_row}, 'notified': False, 'notify_error': '',
            'finished': True, 'stop_reason': 'completed',
        }
        state = self.root / 'old_state.json'
        state.write_text(json.dumps(old_state), encoding='utf-8')
        run_obj = orch.Run(plan, state, 'rold')
        result = api._run_result(run_obj)
        workers = {item['role']: item for item in result['steps'][0]['workers']}
        self.assertEqual((workers['impl']['worker_id'], workers['review']['worker_id']),
                         ('wimpl', 'wreview'))

    def test_run_request_id_comes_from_structured_data_not_error_text(self):
        plan = self.run_plan(self.root, [self.step('s1')], 'reqid_plan.json')
        state = self.root / 'reqid_state.json'

        def waiting(self_run, step, row):
            store = rt.WorkerStore(None, 'rreq', 'w')
            store.write_state(dict(status=rt.WAITING_PERMISSION, attempt_id='a',
                                   permission_request_id='p'))
            store.write_permission_request('p', {})
            store.write_permission_response('p', 'allow', attempt_id='a')
            store.consume_permission_response('p')
            row.update(worker_id='w', attempt_id='a', status='NEEDS_INPUT',
                       error='WAITING_INPUT w --attempt-id a --request-id  scope=command {}')
            raise orch.RunError('WAITING_INPUT w --attempt-id a --request-id  scope=command',
                                status='NEEDS_INPUT')

        with patch.object(orch.Run, 'run_step', waiting):
            data, _ = self.invoke('run', '--plan', plan, '--state', state,
                                  '--run-id', 'rreq', '--json', code=1)
        step = data['result']['steps'][0]
        self.assertEqual(step['request_id'], '')
        self.assertNotEqual(step['request_id'], 'scope=command')

    def test_parallel_request_id_comes_from_structured_data_not_error_text(self):
        repo = self.repo()
        plan = self.run_plan(repo, [self.step('s1')], 'preqid_plan.json')
        state = self.root / 'preqid_state.json'

        def waiting(run, timeout=None, *, out=None, emit=None):
            store = rt.WorkerStore(None, 'rpw', 'w1')
            store.write_state(dict(status=rt.WAITING_PERMISSION, attempt_id='a',
                                   permission_request_id='p'))
            store.write_permission_request('p', {})
            store.write_permission_response('p', 'allow', attempt_id='a')
            store.consume_permission_response('p')
            run.state['steps']['s1'].update(
                status='NEEDS_INPUT', worker_id='w1',
                attempt_id='a',
                error='WAITING_INPUT w1 --attempt-id a --request-id  scope=command {}')
            return 1

        with patch.object(orch.ParallelRun, 'execute', waiting):
            data, _ = self.invoke('run-parallel', '--plan', plan, '--state', state,
                                  '--run-id', 'rpw', '--json', code=1)
        step = data['result']['steps'][0]
        self.assertEqual(step['request_id'], '')
        self.assertNotEqual(step['request_id'], 'scope=command')

    def test_run_json_redacts_step_secret_before_verify_truncation(self):
        secret = 'supersecret-token'
        script = ("import os, sys; print('x' * 190 + os.environ['API_TOKEN'] + 'y' * 50); "
                  "sys.exit(3)")
        plan = self.run_plan(self.root, [self.step(
            's1', env={'API_TOKEN': secret}, verify_cmd=[sys.executable, '-c', script])],
            'boundary_plan.json')
        state = self.root / 'boundary_state.json'

        def run_step(self_run, step, row):
            self_run.verify_step(step, row)

        with patch.object(orch.Run, 'run_step', run_step):
            data, err = self.invoke('run', '--plan', plan, '--state', state,
                                    '--run-id', 'rbound', '--json', code=1)
        combined = json.dumps(data) + err
        self.assertNotIn(secret, combined)
        self.assertNotIn(secret[:10], combined)
        self.assertIn('[REDACTED]', json.dumps(data))

    def test_api_env_secret_redacted_before_truncation_in_run_and_parallel(self):
        secret = 'supersecret-token'
        script = ("import os, sys; print('x' * 190 + os.environ['API_TOKEN'] + 'y' * 50); "
                  "sys.exit(3)")
        plan = self.run_plan(self.root, [self.step(
            's1', verify_cmd=[sys.executable, '-c', script])], 'api_secret_plan.json')
        state = self.root / 'api_secret_state.json'

        def run_step(self_run, step, row):
            self_run.verify_step(step, row)

        err = StringIO()
        with patch.object(orch.Run, 'run_step', run_step):
            with self.assertRaises(api.LiteOrcheError) as ctx:
                api.run(plan, state, 'rapisec', env={'API_TOKEN': secret}, out=err)
        combined = json.dumps(ctx.exception.result) + ctx.exception.message + err.getvalue()
        self.assertNotIn(secret, combined)
        self.assertNotIn(secret[:10], combined)
        self.assertIn('[REDACTED]', json.dumps(ctx.exception.result))

        repo = self.repo()
        setup = [sys.executable, '-c',
                 "import os, sys; print('x' * 290 + os.environ['API_TOKEN'] + 'y' * 50); "
                 "sys.exit(2)"]
        pplan = self.run_plan(repo, [self.step('s1', allow=['a.txt'], setup_cmd=setup,
                                               timeout=30)], 'api_par_secret.json')
        pstate = self.root / 'api_par_secret_state.json'

        def fake_execute(self_run, timeout=None, *, out=None, emit=None):
            wt_mod = orch._require_worktrees()
            step = self_run.steps[0]
            self_run._start_step(wt_mod, step, self_run.state['steps']['s1'])
            return 1

        perr = StringIO()
        with patch.object(parallel_run.ParallelRun, 'execute', fake_execute):
            with self.assertRaises(api.LiteOrcheError) as ctx:
                api.run_parallel(pplan, pstate, 'rparsec', env={'API_TOKEN': secret},
                                 out=perr)
        combined = json.dumps(ctx.exception.result) + ctx.exception.message + perr.getvalue()
        self.assertNotIn(secret, combined)
        self.assertNotIn(secret[:10], combined)
        self.assertIn('[REDACTED]', json.dumps(ctx.exception.result))

    def test_normalized_reply_reason_masks_secret_in_run_and_parallel(self):
        secret = 'SECRET*TOKEN'
        normalized = 'secrettoken'
        reply = 'ID: s1\nStatus: ' + secret + '\nVerification: pass'
        repo = self.repo()

        def prepare(store, attempt, prompt, spec, session=None, retry_of=None,
                    sandbox=None, **kwargs):
            return {'run_id': store.run_id, 'worker_id': store.worker_id,
                    'attempt_id': attempt, 'spec': dict(spec, read_only=False),
                    'provider_name': 'fake', 'model': None, 'adapter': 'x:y',
                    'cmd': [], 'cwd': str(repo), 'prompt': prompt,
                    'live_permission': False, 'retry_of': retry_of,
                    'store_root': str(store.root), 'usage_root': str(store.root),
                    'profile_home': None}

        def launch(exe, script, path, store, env=None, ready_timeout=10.0):
            data = json.loads(Path(path).read_text(encoding='utf-8'))
            store.write_state(dict(status=rt.COMPLETED, attempt_id=data['attempt_id'],
                                   last_message=reply))

        with patch.object(orch, 'prepare_launch', side_effect=prepare), \
             patch.object(orch, 'launch_detached_supervisor', side_effect=launch):
            run_plan = self.run_plan(repo, [self.step(
                's1', env={'API_TOKEN': secret})], 'norm_run.json')
            run_state = self.root / 'norm_run_state.json'
            code, out, err = self.capture(
                cli.main, ['run', '--plan', str(run_plan), '--state', str(run_state),
                           '--run-id', 'rnorm', '--json'])
            self.assertEqual(code, 1)
            combined = out + err
            self.assertNotIn("invalid status '" + normalized + "'", combined)
            self.assertIn("invalid status '[redacted]'", combined.lower())

            par_plan = self.run_plan(repo, [self.step(
                's1', allow=['a.txt'], env={'API_TOKEN': secret})], 'norm_par.json')
            par_state = self.root / 'norm_par_state.json'
            code_text, _, _ = self.capture(
                cli.main, ['run-parallel', '--plan', str(par_plan), '--state',
                           str(par_state), '--run-id', 'rnormp'])
            self.assertEqual(code_text, 1)
            code, out, err = self.capture(
                cli.main, ['run-parallel', '--plan', str(par_plan), '--state',
                           str(par_state), '--run-id', 'rnormp', '--json'])
            self.assertEqual(code, 1)
            combined = out + err
            self.assertNotIn("invalid status '" + normalized + "'", combined)
            self.assertIn("invalid status '[REDACTED]'", combined)

    def test_parallel_invalid_env_value_rejected_before_state_and_worktree(self):
        repo = self.repo()
        plan = self.run_plan(repo, [self.step(
            's1', allow=['a.txt'], env={'RETRIES': 3})], 'bad_env_plan.json')
        for dry in (False, True):
            with self.subTest(dry=dry):
                state = self.root / ('bad_env_%s.json' % dry)
                extra = ['--dry-run'] if dry else []
                code, out, err = self.capture(
                    cli.main, ['run-parallel', '--plan', str(plan), '--state', str(state),
                               '--run-id', 'rbad', *extra])
                self.assertEqual(code, 2, err)
                self.assertFalse(state.exists())
                code, out, err = self.capture(
                    cli.main, ['run-parallel', '--plan', str(plan), '--state', str(state),
                               '--run-id', 'rbad', *extra, '--json'])
                self.assertEqual(code, 2)
                self.assertEqual(json.loads(out)['error']['code'], 'invalid_request')
                self.assertFalse(state.exists())
        self.assertFalse((self.home / 'worktrees').exists())

    def test_multiline_crlf_secret_reason_masked_on_json_resume(self):
        repo = self.repo()
        secret = 'FIRSTLINE\r\nSECOND-LINE-SECRET'
        reply = 'ID: s1\nStatus: FIRSTLINE\r\nVerification: pass'
        plan = self.run_plan(repo, [self.step(
            's1', allow=['a.txt'], env={'API_TOKEN': secret})], 'crlf_plan.json')
        state = self.root / 'crlf_state.json'

        def prepare(store, attempt, prompt, spec, session=None, retry_of=None,
                    sandbox=None, **kwargs):
            return {'run_id': store.run_id, 'worker_id': store.worker_id,
                    'attempt_id': attempt, 'spec': dict(spec, read_only=False),
                    'provider_name': 'fake', 'model': None, 'adapter': 'x:y',
                    'cmd': [], 'cwd': str(repo), 'prompt': prompt,
                    'live_permission': False, 'retry_of': retry_of,
                    'store_root': str(store.root), 'usage_root': str(store.root),
                    'profile_home': None}

        def launch(exe, script, path, store, env=None, ready_timeout=10.0):
            data = json.loads(Path(path).read_text(encoding='utf-8'))
            store.write_state(dict(status=rt.COMPLETED, attempt_id=data['attempt_id'],
                                   last_message=reply))

        with patch.object(orch, 'prepare_launch', side_effect=prepare), \
             patch.object(orch, 'launch_detached_supervisor', side_effect=launch):
            code, _, _ = self.capture(
                cli.main, ['run-parallel', '--plan', str(plan), '--state', str(state),
                           '--run-id', 'rcrlf'])
            self.assertEqual(code, 1)
            saved = json.loads(state.read_text(encoding='utf-8'))
            self.assertIn('firstline', saved['steps']['s1']['error'])
            code, out, err = self.capture(
                cli.main, ['run-parallel', '--plan', str(plan), '--state', str(state),
                           '--run-id', 'rcrlf', '--json'])
            self.assertEqual(code, 1)
            self.assertNotIn('firstline', out + err)
            self.assertIn('[REDACTED]', out + err)
            with self.assertRaises(api.LiteOrcheError) as ctx:
                api.run_parallel(plan, state, 'rcrlf')
            combined = (json.dumps(ctx.exception.result) + ctx.exception.message)
            self.assertNotIn('firstline', combined)
            self.assertIn('[REDACTED]', combined)

    def test_json_escaped_uppercase_nonascii_secret_reason_masked(self):
        repo = self.repo()
        secret = 'ÄBCDEF'
        escaped = json.dumps(secret, ensure_ascii=True).strip('"')
        reply = 'ID: s1\nStatus: ' + escaped + '\nVerification: pass'
        plan = self.run_plan(repo, [self.step(
            's1', allow=['a.txt'], env={'API_TOKEN': secret})], 'nonascii_plan.json')
        state = self.root / 'nonascii_state.json'

        def prepare(store, attempt, prompt, spec, session=None, retry_of=None,
                    sandbox=None, **kwargs):
            return {'run_id': store.run_id, 'worker_id': store.worker_id,
                    'attempt_id': attempt, 'spec': dict(spec, read_only=False),
                    'provider_name': 'fake', 'model': None, 'adapter': 'x:y',
                    'cmd': [], 'cwd': str(repo), 'prompt': prompt,
                    'live_permission': False, 'retry_of': retry_of,
                    'store_root': str(store.root), 'usage_root': str(store.root),
                    'profile_home': None}

        def launch(exe, script, path, store, env=None, ready_timeout=10.0):
            data = json.loads(Path(path).read_text(encoding='utf-8'))
            store.write_state(dict(status=rt.COMPLETED, attempt_id=data['attempt_id'],
                                   last_message=reply))

        with patch.object(orch, 'prepare_launch', side_effect=prepare), \
             patch.object(orch, 'launch_detached_supervisor', side_effect=launch):
            code, _, _ = self.capture(
                cli.main, ['run-parallel', '--plan', str(plan), '--state', str(state),
                           '--run-id', 'rnonascii'])
            self.assertEqual(code, 1)
            saved = json.loads(state.read_text(encoding='utf-8'))
            self.assertIn(escaped.lower(), saved['steps']['s1']['error'])
            code, out, err = self.capture(
                cli.main, ['run-parallel', '--plan', str(plan), '--state', str(state),
                           '--run-id', 'rnonascii', '--json'])
            self.assertEqual(code, 1)
            combined = out + err
            self.assertNotIn(escaped.lower(), combined)
            self.assertNotIn(secret, combined)
            self.assertIn('[REDACTED]', combined)

    def test_saved_dot_secret_status_reason_hidden_on_json_resume(self):
        repo = self.repo()
        secret = 'MySecretPass123.'
        reply = 'ID: s1\nStatus: ' + secret + '\nVerification: pass'
        plan = self.run_plan(repo, [self.step(
            's1', allow=['a.txt'], env={'API_TOKEN': secret})], 'dot_plan.json')
        state = self.root / 'dot_state.json'

        def prepare(store, attempt, prompt, spec, session=None, retry_of=None,
                    sandbox=None, **kwargs):
            return {'run_id': store.run_id, 'worker_id': store.worker_id,
                    'attempt_id': attempt, 'spec': dict(spec, read_only=False),
                    'provider_name': 'fake', 'model': None, 'adapter': 'x:y',
                    'cmd': [], 'cwd': str(repo), 'prompt': prompt,
                    'live_permission': False, 'retry_of': retry_of,
                    'store_root': str(store.root), 'usage_root': str(store.root),
                    'profile_home': None}

        def launch(exe, script, path, store, env=None, ready_timeout=10.0):
            data = json.loads(Path(path).read_text(encoding='utf-8'))
            store.write_state(dict(status=rt.COMPLETED, attempt_id=data['attempt_id'],
                                   last_message=reply))

        with patch.object(orch, 'prepare_launch', side_effect=prepare), \
             patch.object(orch, 'launch_detached_supervisor', side_effect=launch):
            code, _, _ = self.capture(
                cli.main, ['run-parallel', '--plan', str(plan), '--state', str(state),
                           '--run-id', 'rdot'])
            self.assertEqual(code, 1)
            saved = json.loads(state.read_text(encoding='utf-8'))
            self.assertIn("invalid status 'mysecretpass123'",
                          saved['steps']['s1']['error'])
            code, out, err = self.capture(
                cli.main, ['run-parallel', '--plan', str(plan), '--state', str(state),
                           '--run-id', 'rdot', '--json'])
            self.assertEqual(code, 1)
            combined = out + err
            self.assertNotIn('mysecretpass123', combined)
            self.assertIn("invalid status '[REDACTED]'", combined)
            data = json.loads(out)
            self.assertIn("invalid status '[REDACTED]'",
                          data['result']['steps'][0]['error'])
            with self.assertRaises(api.LiteOrcheError) as ctx:
                api.run_parallel(plan, state, 'rdot')
            combined = json.dumps(ctx.exception.result) + ctx.exception.message
            self.assertNotIn('mysecretpass123', combined)
            self.assertIn("invalid status '[REDACTED]'", combined)

    def _saved_reason_resume(self, plan, state, run_id):
        def prepare(store, attempt, prompt, spec, session=None, retry_of=None,
                    sandbox=None, **kwargs):
            return {'run_id': store.run_id, 'worker_id': store.worker_id,
                    'attempt_id': attempt, 'spec': dict(spec, read_only=False),
                    'provider_name': 'fake', 'model': None, 'adapter': 'x:y',
                    'cmd': [], 'cwd': str(plan.parent), 'prompt': prompt,
                    'live_permission': False, 'retry_of': retry_of,
                    'store_root': str(store.root), 'usage_root': str(store.root),
                    'profile_home': None}

        return prepare

    def test_truncated_saved_reason_is_hidden_on_json_resume(self):
        repo = self.repo()
        secret = 'TruncSecretPass_' + 'Q' * 300
        reply = 'ID: s1\nStatus: blocked: ' + secret + '\nVerification: pass'
        plan = self.run_plan(repo, [self.step(
            's1', allow=['a.txt'], env={'API_TOKEN': secret})], 'trunc_plan.json')
        state = self.root / 'trunc_state.json'
        prepare = self._saved_reason_resume(plan, state, 'rtrunc')

        def launch(exe, script, path, store, env=None, ready_timeout=10.0):
            data = json.loads(Path(path).read_text(encoding='utf-8'))
            store.write_state(dict(status=rt.COMPLETED, attempt_id=data['attempt_id'],
                                   last_message=reply))

        with patch.object(orch, 'prepare_launch', side_effect=prepare), \
             patch.object(orch, 'launch_detached_supervisor', side_effect=launch):
            code, _, _ = self.capture(
                cli.main, ['run-parallel', '--plan', str(plan), '--state', str(state),
                           '--run-id', 'rtrunc'])
            self.assertEqual(code, 1)
            saved = json.loads(state.read_text(encoding='utf-8'))
            error = saved['steps']['s1']['error']
            self.assertEqual(len(error), 300)
            self.assertIn('truncsecretpass_', error)
            self.assertFalse(error.endswith("'"))
            code, out, err = self.capture(
                cli.main, ['run-parallel', '--plan', str(plan), '--state', str(state),
                           '--run-id', 'rtrunc', '--json'])
            self.assertEqual(code, 1)
            combined = out + err
            self.assertNotIn('truncsecretpass_', combined)
            self.assertIn("invalid status '[REDACTED]'", combined)
            self.assertIn('PREDICTION: clean', combined)
            data = json.loads(out)
            self.assertEqual(data['result']['steps'][0]['error'],
                             "invalid status '[REDACTED]'")
            with self.assertRaises(api.LiteOrcheError) as ctx:
                api.run_parallel(plan, state, 'rtrunc')
            combined = json.dumps(ctx.exception.result) + ctx.exception.message
            self.assertNotIn('truncsecretpass_', combined)
            self.assertIn("invalid status '[REDACTED]'", combined)

    def test_saved_reason_with_existing_redacted_quote_is_fully_hidden(self):
        repo = self.repo()
        secret1 = 'lower_tok_1234'
        secret2 = 'MixedSecret_5678'
        reply = 'ID: s1\nStatus: blocked: [REDACTED] ' + secret2 + '\nVerification: pass'
        plan = self.run_plan(repo, [self.step(
            's1', allow=['a.txt'], env={'LOWER_TOKEN': secret1, 'API_TOKEN': secret2})],
            'twosecret_plan.json')
        state = self.root / 'twosecret_state.json'
        prepare = self._saved_reason_resume(plan, state, 'rtwo')

        def launch(exe, script, path, store, env=None, ready_timeout=10.0):
            data = json.loads(Path(path).read_text(encoding='utf-8'))
            store.write_state(dict(status=rt.COMPLETED, attempt_id=data['attempt_id'],
                                   last_message=reply))

        with patch.object(orch, 'prepare_launch', side_effect=prepare), \
             patch.object(orch, 'launch_detached_supervisor', side_effect=launch):
            code, _, _ = self.capture(
                cli.main, ['run-parallel', '--plan', str(plan), '--state', str(state),
                           '--run-id', 'rtwo'])
            self.assertEqual(code, 1)
            saved = json.loads(state.read_text(encoding='utf-8'))
            self.assertIn('[redacted] mixedsecret_5678',
                          saved['steps']['s1']['error'])
            code, out, err = self.capture(
                cli.main, ['run-parallel', '--plan', str(plan), '--state', str(state),
                           '--run-id', 'rtwo', '--json'])
            self.assertEqual(code, 1)
            combined = out + err
            self.assertNotIn('mixedsecret_5678', combined)
            self.assertIn("invalid status '[REDACTED]'", combined)
            data = json.loads(out)
            self.assertEqual(data['result']['steps'][0]['error'],
                             "invalid status '[REDACTED]'")
            with self.assertRaises(api.LiteOrcheError) as ctx:
                api.run_parallel(plan, state, 'rtwo')
            combined = json.dumps(ctx.exception.result) + ctx.exception.message
            self.assertNotIn('mixedsecret_5678', combined)
            self.assertIn("invalid status '[REDACTED]'", combined)

    def test_setup_failure_text_kept_in_top_level_and_resume(self):
        repo = self.repo()
        phrase = "migration error: invalid status 'PENDING' for job #42; expected READY"
        setup = [sys.executable, '-c', "print(%r); raise SystemExit(2)" % phrase]
        plan = self.run_plan(
            repo, [self.step('s1', allow=['a.txt'],
                             env={'API_TOKEN': 'secret-value-1234'},
                             setup_cmd=setup)], 'setup_text_plan.json')
        state = self.root / 'setup_text_state.json'
        data, err = self.invoke('run-parallel', '--plan', plan, '--state', state,
                                '--run-id', 'rsetuptext', '--json', code=1)
        combined = json.dumps(data) + err
        self.assertIn(phrase, combined)
        self.assertIn(phrase, data['result']['error'])
        self.assertIn(phrase, data['error']['message'])
        self.assertIn(phrase, data['result']['output'])
        self.assertIn(phrase, data['result']['steps'][0]['error'])
        self.assertNotIn('secret-value-1234', combined)

        api_state = self.root / 'setup_text_api.json'
        with self.assertRaises(api.LiteOrcheError) as ctx:
            api.run_parallel(plan, api_state, 'rsetuptextapi')
        self.assertIn(phrase, ctx.exception.message + json.dumps(ctx.exception.result))

        resume_state = self.root / 'setup_text_resume.json'
        code, _, _ = self.capture(
            cli.main, ['run-parallel', '--plan', str(plan), '--state', str(resume_state),
                       '--run-id', 'rsetupres'])
        self.assertEqual(code, 1)
        saved = json.loads(resume_state.read_text(encoding='utf-8'))
        self.assertIn(phrase, saved['steps']['s1']['error'])
        data, err = self.invoke('run-parallel', '--plan', plan, '--state', resume_state,
                                '--run-id', 'rsetupres', '--json', code=1)
        combined = json.dumps(data) + err
        self.assertIn(phrase, combined)
        self.assertIn(phrase, data['result']['error'])
        self.assertIn(phrase, data['error']['message'])
        self.assertIn(phrase, data['result']['steps'][0]['error'])
        self.assertIn(phrase, data['result']['output'])
        self.assertNotIn('secret-value-1234', combined)
        with self.assertRaises(api.LiteOrcheError) as ctx:
            api.run_parallel(plan, resume_state, 'rsetupres')
        self.assertIn(phrase, ctx.exception.message + json.dumps(ctx.exception.result))

    def test_top_level_error_keeps_no_secret_step_reason(self):
        repo = self.repo()
        replies = {
            's1': 'ID: s1\nStatus: blocked: missing SDK\nVerification: pass',
            's2': 'ID: s2\nStatus: in progress\nVerification: pass',
        }
        plan = self.run_plan(repo, [
            self.step('s1', allow=['a.txt']),
            self.step('s2', allow=['a.txt'], env={'API_TOKEN': 'secret-value-1234'}),
        ], 'top_reason_plan.json')

        def prepare(store, attempt, prompt, spec, session=None, retry_of=None,
                    sandbox=None, **kwargs):
            return {'run_id': store.run_id, 'worker_id': store.worker_id,
                    'attempt_id': attempt, 'spec': dict(spec, read_only=False),
                    'provider_name': 'fake', 'model': None, 'adapter': 'x:y',
                    'cmd': [], 'cwd': str(repo), 'prompt': prompt,
                    'live_permission': False, 'retry_of': retry_of,
                    'store_root': str(store.root), 'usage_root': str(store.root),
                    'profile_home': None}

        def launch(exe, script, path, store, env=None, ready_timeout=10.0):
            data = json.loads(Path(path).read_text(encoding='utf-8'))
            store.write_state(dict(status=rt.COMPLETED, attempt_id=data['attempt_id'],
                                   last_message=replies[data['spec']['step_id']]))

        expected = "invalid status 'blocked: missing sdk'"
        with patch.object(orch, 'prepare_launch', side_effect=prepare), \
             patch.object(orch, 'launch_detached_supervisor', side_effect=launch):
            state = self.root / 'top_reason_state.json'
            data, err = self.invoke('run-parallel', '--plan', plan, '--state', state,
                                    '--run-id', 'rtop', '--json', code=1)
            self.assertEqual(data['result']['steps'][0]['error'], expected)
            self.assertEqual(data['result']['error'], expected)
            self.assertEqual(data['error']['message'], expected)
            self.assertIn(expected, data['result']['output'])
            api_state = self.root / 'top_reason_api.json'
            with self.assertRaises(api.LiteOrcheError) as ctx:
                api.run_parallel(plan, api_state, 'rtopapi')
            self.assertEqual(ctx.exception.message, expected)

            resume_state = self.root / 'top_reason_resume.json'
            code, _, _ = self.capture(
                cli.main, ['run-parallel', '--plan', str(plan), '--state',
                           str(resume_state), '--run-id', 'rtopres'])
            self.assertEqual(code, 1)
            saved = json.loads(resume_state.read_text(encoding='utf-8'))
            self.assertEqual(saved['steps']['s1']['error'], expected)
            data, err = self.invoke('run-parallel', '--plan', plan, '--state',
                                    resume_state, '--run-id', 'rtopres', '--json', code=1)
            self.assertEqual(data['result']['steps'][0]['error'], expected)
            self.assertEqual(data['result']['error'], expected)
            self.assertEqual(data['error']['message'], expected)
            self.assertIn(expected, data['result']['output'])
            with self.assertRaises(api.LiteOrcheError) as ctx:
                api.run_parallel(plan, resume_state, 'rtopres')
            self.assertEqual(ctx.exception.message, expected)

    def test_setup_failure_masks_password_with_star(self):
        repo = self.repo()
        secret = 'a*B7'
        setup = [sys.executable, '-c',
                 "import os, sys; print('PASSWORD=' + os.environ['PASSWORD']); sys.exit(2)"]
        plan = self.run_plan(
            repo, [self.step('s1', allow=['a.txt'], env={'PASSWORD': secret},
                             setup_cmd=setup)], 'star_plan.json')
        state = self.root / 'star_state.json'
        data, err = self.invoke('run-parallel', '--plan', plan, '--state', state,
                                '--run-id', 'rpstar', '--json', code=1)
        combined = json.dumps(data) + err
        self.assertNotIn(secret, combined)
        self.assertIn('[REDACTED]', combined)
        self.assertIn('[REDACTED]', data['result']['steps'][0]['error'])

    def test_parallel_env_names_and_string_contents_keep_baseline_codes(self):
        repo = self.repo()
        plan = self.run_plan(repo, [self.step(
            's1', allow=['a.txt'],
            env={'MY-KEY': 'v', 'spring.profiles.active': 'test'})], 'envnames_plan.json')
        dry_state = self.root / 'envnames_dry_state.json'
        code, _, err = self.capture(
            cli.main, ['run-parallel', '--plan', str(plan), '--state', str(dry_state),
                       '--run-id', 'renvname', '--dry-run'])
        self.assertEqual(code, 0, err)
        self.assertFalse(dry_state.exists())
        run_state = self.root / 'envnames_run_state.json'
        code, _, err = self.capture(
            cli.main, ['run-parallel', '--plan', str(plan), '--state', str(run_state),
                       '--run-id', 'renvname'])
        self.assertEqual(code, 1, err)
        self.assertTrue(run_state.exists())
        code, _, err = self.capture(
            cli.main, ['run-parallel', '--plan', str(plan), '--state', str(run_state),
                       '--run-id', 'renvname'])
        self.assertNotEqual(code, 2, err)

    def test_parallel_string_path_env_keeps_baseline_codes(self):
        repo = self.repo()
        plan = self.run_plan(repo, [self.step(
            's1', allow=['a.txt'], env={'PATH': os.defpath})], 'path_plan.json')
        dry_state = self.root / 'path_dry_state.json'
        code, _, err = self.capture(
            cli.main, ['run-parallel', '--plan', str(plan), '--state', str(dry_state),
                       '--run-id', 'rpath', '--dry-run'])
        self.assertEqual(code, 0, err)
        self.assertFalse(dry_state.exists())
        run_state = self.root / 'path_run_state.json'
        code, _, err = self.capture(
            cli.main, ['run-parallel', '--plan', str(plan), '--state', str(run_state),
                       '--run-id', 'rpath'])
        self.assertEqual(code, 1, err)
        self.assertTrue(run_state.exists())
        code, _, err = self.capture(
            cli.main, ['run-parallel', '--plan', str(plan), '--state', str(run_state),
                       '--run-id', 'rpath'])
        self.assertNotEqual(code, 2, err)


if __name__ == '__main__':
    unittest.main()
