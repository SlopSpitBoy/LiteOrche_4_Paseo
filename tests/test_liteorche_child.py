"""Child rounds use fake providers and the real worktree and checkpoint paths."""

import datetime
import json
import os
import re
from pathlib import Path
import sys
import textwrap
import threading
import time
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_liteorche_worktrees import FakeAdapter, WorktreeTestBase
from liteorche import api, child, cli, detach, orchestration as orch, parallel_run, runtime as rt, watch


DONE = dict(action='done', report='ready')


def task(path='a.txt'):
    return dict(title='Part', brief='Change ' + path, allow=[path])


def batch(*paths):
    return dict(action='run', steps=[task(path) for path in paths or ('a.txt',)])


class ChildTests(WorktreeTestBase):
    def setUp(self):
        super().setUp()
        isolated = patch.dict(os.environ, HOME=str(self.home), USERPROFILE=str(self.home),
                              GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM='1')
        isolated.start()
        self.addCleanup(isolated.stop)
        self.repo = self._git_repo()
        self.state = self.root / 'state.json'
        self.step = self._pstep('main', provider='claude', worker_provider='fake', child=True,
                                worker_thinking='medium', verify_cmd=['check'], review=True,
                                review_provider='pi', allow=['a.txt', 'b.txt'])
        self.plan = dict(cwd=str(self.repo), steps=[self.step])
        self.replies = {'main': [batch(), DONE]}
        self.launches = []
        self.fail = set()
        self.ask = None
        self.barrier = None
        orch.ADAPTERS.update(claude=FakeAdapter, pi=FakeAdapter)
        FakeAdapter.script = 'unused'
        for name, kwargs in [('launch_detached_supervisor', dict(side_effect=self.launch)),
                             ('run_verify', dict(return_value=(0, 'checked')))]:
            mock = patch.object(orch, name, **kwargs)
            setattr(self, name, mock.start())
            self.addCleanup(mock.stop)

    def saved(self):
        return json.loads(self.state.read_text(encoding='utf-8'))

    def launch(self, exe, script, path, store, env=None):
        data = json.loads(Path(path).read_text(encoding='utf-8'))
        spec = data['spec']
        sid = env['LITEORCHE_STEP_ID']
        tag = spec['step_id']
        phase = spec['phase'].split()[0]
        row = self.saved()['steps'][sid]
        if not data['retry_of']:
            self.assertEqual((store.worker_id, data['attempt_id']), (row['worker_id'], row['attempt_id']))
            self.assertEqual(row['status'], 'launching')
        self.assertEqual(data['cwd'], row['worktree_path'])
        self.launches.append(data)
        if self.barrier and (tag == sid or (phase == 'child' and not row['round'])):
            self.barrier.wait(timeout=10)
        status = rt.COMPLETED
        if phase == 'child':
            self.assertTrue(spec['read_only'])
            self.assertEqual(spec['allow'], [])
            answer = self.replies[sid].pop(0)
            if answer is None:
                status = rt.FAILED
            text = answer if isinstance(answer, str) else json.dumps(answer)
        elif phase == 'review':
            self.assertTrue(spec['read_only'])
            text = f'ID: {tag}\nStatus: ' + ('needs-fix' if tag in self.fail else 'pass')
        elif tag == self.ask and not data['retry_of']:
            status, text = rt.RETRY_WITH_APPROVAL, ''
            store.append_event(dict(type='PERMISSION_DENIED', data=dict(
                req_id='permit', request=dict(tool_name='Edit'))))
        else:
            self.assertFalse(spec['read_only'])
            if phase in ('worker', 'fix'):
                self.assertEqual((spec['provider'], spec['thinking']), ('fake', 'medium'))
            if phase == 'worker':
                self.assertEqual(spec['allow'], row['child_steps'][len(row['child_results'])]['allow'])
            (Path(data['cwd']) / spec['allow'][0]).write_text(tag, encoding='utf-8')
            text = f'ID: {tag}\nStatus: done\nVerification: skipped\nNotes: private transcript'
            if tag in self.fail:
                status = rt.FAILED
        store.write_state(dict(attempt_id=data['attempt_id'], status=status, last_message=text,
                               read_only=spec['read_only'], session_id='session'))

    def execute(self):
        run = orch.ParallelRun(self.plan, self.state, 'test')
        code, _, _ = self._capture(run.execute)
        return code, run

    def test_child_verification_marker_lifetime(self):
        def check(*args, **kwargs):
            now = datetime.datetime.now(datetime.timezone.utc)
            rows = watch.collect(self.home, now, now)
            active, = [r for r in rows if r['phase'] == 'verify']
            marker = watch._load(active['dir'] / 'verifying.json')
            self.assertEqual(marker['pid'], os.getpid())
            self.assertLessEqual(watch._time(marker['started_at']), now)
            self.assertGreater(watch._time(marker['expires_at']), now)
            return 0, 'checked'

        self.run_verify.side_effect = check
        self.assertEqual(self.execute()[0], 0)
        self.assertTrue(self.run_verify.called)
        self.assertFalse(list(self.home.rglob('verifying.json')))

    def test_marker_io_errors_do_not_affect_verification(self):
        from unittest.mock import Mock
        run = Mock(run_id='run')
        run._rt_kwargs.return_value = {}
        row = dict(worker_id='worker', attempt_id='a1')
        step = dict(verify_cmd=['check'], timeout=10)
        with patch.object(orch, 'lookup', return_value=Mock(worker_dir=self.root)):
            for obj, method in [(orch, 'atomic_write_json'), (Path, 'unlink')]:
                with patch.object(obj, method, side_effect=PermissionError) as failure:
                    result = orch.verify_worker(run, row, step, self.repo, {})
                    self.assertEqual(result, (0, 'checked'))
                    failure.assert_called_once()
        self.assertEqual(self.run_verify.call_count, 2)

    def test_two_rounds_with_scoped_workers_and_final_fix(self):
        self.replies['main'] = [batch('a.txt', 'b.txt'), batch(), DONE]
        self.fail.add('main-rev1')
        self.run_verify.return_value = 0, 'checked' + 'x' * 400 + 'private log'
        result = api.run_parallel(self.plan, self.state)
        self.assertEqual(result['status'], 'completed')
        self.assertEqual(self.run_verify.call_count, 5)
        self.assertEqual([d['spec']['phase'] for d in self.launches], [
            'child 0/3', 'worker 1/3', 'worker 1/3', 'child 1/3', 'worker 2/3', 'child 2/3',
            'review 2/3', 'fix 2/3', 'review 2/3'])
        for index in (1, 2, 4):
            self.assertIn('Overall requirement:\nImplement main', self.launches[index]['prompt'])
        for index in (3, 5):
            data = self.launches[index]
            self.assertIn('--resume', data['cmd'])
            self.assertIn('checked', data['prompt'])
            self.assertNotIn('private', data['prompt'])
        self.assertIn('b.txt', self.launches[3]['prompt'])
        review = self.launches[6]['prompt']
        self.assertIn('Original brief:\nImplement main', review)
        self.assertIn('Changed files: a.txt, b.txt', review)
        self.assertEqual(result['steps'][0]['review_status'], 'pass')
        self.assertEqual(set(self.saved()['prediction']['worktrees']), {'main'})

    def test_invalid_reply_retry_and_fresh_session_after_failed_resume(self):
        self.replies['main'] = ['not json', '```json\n' + json.dumps(batch()) + '\n```', None, DONE]
        code, run = self.execute()
        self.assertEqual(code, 0, run.last_output)
        self.assertIn('Expecting value: line 1 column 1 (char 0)', self.launches[1]['prompt'])
        self.assertNotIn('--resume', self.launches[4]['cmd'])
        self.assertIn('checked', self.launches[4]['prompt'])
        self.assertEqual(run.state['steps']['main']['round'], 1)

    def test_strict_schema_and_path_subset(self):
        for invalid in [[], {}, dict(batch(), provider='pi'), dict(action='run', steps=[]),
                        batch(*(['a.txt'] * 6)), dict(DONE, steps=[]), dict(DONE, report=''),
                        dict(action='blocked', reason=123), dict(action='run', steps=[{}]),
                        batch('b.txt'), batch('../a.txt'), batch('d\\..\\a.txt'), batch('C:\\a.txt')]:
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                child.validate_reply(json.dumps(invalid), ['a.txt', '../a.txt', 'd\\..\\a.txt', 'C:\\a.txt'], 1, 2)
        for key in ('provider', 'command', 'env', 'cwd', 'mode', 'child', 'verify_cmd', 'steps'):
            invalid = dict(action='run', steps=[dict(task(), **{key: 'x'})])
            with self.assertRaisesRegex(ValueError, 'unknown keys: ' + key):
                child.validate_reply(json.dumps(invalid), ['a.txt'], 0, 2)
        for text in ['{} {}', 'prefix ' + json.dumps(DONE), '{"action":"done","action":"run"}']:
            with self.assertRaises(ValueError):
                child.validate_reply(text, [], 1, 2)

    def test_plan_validation(self):
        for key, bad in [('provider', 'fake'), ('provider', 'agy'), ('child', 'true'),
                         ('max_rounds', True), ('max_rounds', 0), ('max_rounds', 6),
                         ('review', False), ('review_provider', ''), ('worker_provider', ''),
                         ('worker_thinking', 1), ('verify_cmd', None)]:
            with self.subTest(key=key, bad=bad), self.assertRaises(orch.RunError):
                orch.ParallelRun(dict(self.plan, steps=[dict(self.step, **{key: bad})]), self.state)
        self.assertFalse(self.launches)

    def test_blocked_done_without_round_and_round_limit(self):
        self.replies = {'stop': [dict(action='blocked', reason='missing input')],
                        'early': [DONE, DONE], 'over': [batch(), batch(), batch()],
                        'outside': [batch('other.txt'), batch('other.txt')]}
        self.plan['steps'] = [dict(self.step, step_id=sid, max_rounds=1) for sid in self.replies]
        code, run = self.execute()
        self.assertEqual(code, 1)
        for sid, message in zip(self.replies, ('missing input', 'at least one round', 'max_rounds', 'outside parent')):
            row = run.state['steps'][sid]
            self.assertEqual(row['status'], 'FAILED')
            self.assertIn(message, row['error'])
            self.assertFalse(self.replies[sid])
        self.assertFalse(run.state['prediction']['worktrees'])
        self.run_verify.assert_called_once()

    def test_worker_and_verification_failures_end_only_the_round(self):
        self.replies['main'] = [batch('a.txt', 'b.txt'), batch('a.txt', 'b.txt'), batch(), DONE]
        self.fail.add('main-r1-s1')
        self.run_verify.side_effect = [(1, 'wrong value'), (0, 'fixed'), (0, 'verified')]
        code, run = self.execute()
        self.assertEqual(code, 0, run.last_output)
        self.assertIn('FAILED', self.launches[2]['prompt'])
        self.assertIn('"verify_output": "wrong value"', self.launches[4]['prompt'])
        self.assertEqual(run.state['steps']['main']['changed'], ['a.txt'])

    def test_worker_timeout_reason_survives_resume(self):
        reason = 'main-r1-s1 timeout after 10s'
        with patch.object(parallel_run._WorktreeStep, 'wait_worker',
                          side_effect=[None, orch.RunError(reason, code=124)]), \
                patch.object(orch.usage, 'check_budget',
                             side_effect=[('', []), ('', []), ('limit reached', [])]):
            self.assertEqual(api.run_parallel(self.plan, self.state)['status'], 'limit')
        result = self.saved()['steps']['main']['child_results'][0]
        self.assertEqual((result['status'], result['verify_rc'], result['verify_output']),
                         ('FAILED', None, reason))
        self.assertEqual(api.run_parallel(self.plan, self.state)['status'], 'completed')
        self.assertIn(json.dumps(result), self.launches[2]['prompt'])

    def test_invalid_worker_reply_reason_is_redacted_and_shortened(self):
        secret = 'fake-worker-secret-token'
        self.step['env'] = {'API_TOKEN': secret}
        self.replies['main'] = [batch(), dict(action='blocked', reason='stop')]
        with patch.object(orch, 'matches_expected', return_value=(False, secret + ' ' + 'x' * 400)):
            self.execute()
        output = self.saved()['steps']['main']['child_results'][0]['verify_output']
        self.assertEqual(output, ('main-r1-s1 invalid worker reply: [REDACTED] ' + 'x' * 400)[:300])
        self.assertIn(output, self.launches[2]['prompt'])
        self.assertNotIn(secret, self.launches[2]['prompt'])

    def test_nested_approval_status_json_watch_and_resume(self):
        self.ask = 'main-r1-s1'
        plan = self._plan([self.step], self.repo)
        args = ['run-parallel', '--plan', str(plan), '--state', str(self.state), '--json']
        code, out, err = self._capture(cli.main, args)
        self.assertEqual(code, 1, out + err)
        step = json.loads(out)['result']['steps'][0]
        worker, attempt = (self.launches[1][key] for key in ('worker_id', 'attempt_id'))
        ids = worker, attempt, 'permit'
        self.assertEqual((step['worker_id'], step['attempt_id'], step['request_id']), ids)
        self.assertEqual((step['phase'], step['round'], step['max_rounds']), ('worker', 1, 3))
        status = detach.snapshot(self.state, redact=True)
        self.assertEqual(status['status'], 'needs_input')
        now = datetime.datetime.now(datetime.timezone.utc)
        rows = watch.collect(self.home, now, now)
        for text in (detach.format_status(status), '\n'.join(watch.render(rows, 110))):
            for part in (*ids, 'worker 1/3'):
                self.assertIn(part, text)
        orch.approve(orch.lookup(worker), attempt, 'permit', 'allow')
        code, out, err = self._capture(cli.main, args)
        self.assertEqual(code, 0, out + err)
        self.assertEqual(self.launches[2]['retry_of'], attempt)
        self.assertEqual(len(self.launches), 5)

    def test_limit_with_pending_approval_keeps_json_code_and_both_next_actions(self):
        self.ask = 'main-r1-s1'
        plan = self._plan([self.step, self._pstep('later', provider='pi')], self.repo, max_parallel=1)
        self.probes.return_value = [dict(provider='pi', status='ok', remaining_percent=5)]
        code, out, err = self._capture(cli.main, ['run-parallel', '--plan', str(plan),
                                                 '--state', str(self.state), '--json'])
        self.assertEqual(code, 1, out + err)
        data = json.loads(out)
        self.assertEqual(data['result']['status'], 'limit')
        self.assertEqual(data['result']['steps'][0]['request_id'], 'permit')
        self.assertEqual(data['error']['code'], 'waiting_for_approval')
        status = detach.snapshot(self.state, redact=True)
        self.assertEqual(status['status'], 'limit')
        self.assertIn('approve', status['next'])
        self.assertIn('rerun the same command and state when the limit clears', status['next'])

    def test_clean_limit_stopped_child_still_checks_worker_lock(self):
        self.probes.return_value = [dict(provider='fake', status='ok', remaining_percent=5)]
        result = api.run_parallel(self.plan, self.state)
        step = result['steps'][0]
        self.assertEqual(step['status'], 'limit')
        store = orch.lookup(step['worker_id'], result['run_id'])
        with orch.acquire_lock(store.lock_path), self.assertRaisesRegex(api.LiteOrcheError, 'stop not confirmed'):
            api.clean(self.state, approve=True, force=True)
        self.assertEqual(api.clean(self.state, approve=True, force=True)['cleaned_steps'], ['main'])
        self.assertFalse(Path(step['worktree_path']).exists())

    def test_limit_before_worker_and_next_child_resumes_exactly_once(self):
        providers = []

        def budget(root, provider, windows):
            providers.append(provider)
            return ('limit reached' if len(providers) in (2, 4) else ''), []

        with patch.object(orch.usage, 'check_budget', side_effect=budget):
            for index, phase in enumerate(('worker', 'child'), 1):
                result = api.run_parallel(self.plan, self.state)
                self.assertEqual((result['status'], result['finished']), ('limit', False))
                self.assertEqual(result['steps'][0]['phase'], phase)
                self.assertIn(phase + ' 1/3', detach.format_status(detach.snapshot(self.state)))
                self.assertEqual(len(self.launches), index)
                self.assertFalse(self.saved()['prediction']['worktrees'])
            self.assertEqual(api.run_parallel(self.plan, self.state)['status'], 'completed')
        self.assertEqual(providers, ['claude', 'fake', 'fake', 'claude', 'claude', 'pi'])
        self.assertEqual(len(self.launches), 4)

    def test_interrupt_each_distinct_checkpoint_and_reattach_without_repeating(self):
        self.replies['main'] = ['bad', batch('a.txt', 'b.txt'), DONE]
        seen = set()
        save = parallel_run._WorktreeStep.save

        def interrupt(run):
            save(run)
            row = run.row
            work = row.get('child_work', {})
            key = (row['phase'], row['round'], row['status'], row.get('attempt_id'),
                   row.get('child_waiting'), row.get('child_error'), row.get('child_done'),
                   len(row.get('child_results', [])), work.get('status'), work.get('check_rc'),
                   work.get('verify_rc'), row.get('verify_rc'), row.get('review_done'))
            if row['status'] != 'launching' and key not in seen:
                seen.add(key)
                raise KeyboardInterrupt

        with patch.object(parallel_run._WorktreeStep, 'save', interrupt):
            for _ in range(60):
                code, run = self.execute()
                if code == 0:
                    break
                self.assertEqual(run.state['steps']['main']['error'], 'KeyboardInterrupt', run.last_output)
        self.assertEqual(code, 0, run.last_output)
        self.assertGreater(len(seen), 18)
        self.assertEqual(self.run_verify.call_count, 3)
        self.assertEqual(len(self.launches), 6)

    def test_reattach_live_worker_after_start_before_running_checkpoint(self):
        start = orch.start
        original_wait = orch.wait_worker
        finished = {}

        def interrupt(store, data, **kwargs):
            start(store, data, **kwargs)
            if data['spec']['phase'].startswith('worker'):
                finished.update(store.read_state())
                store.write_state(dict(finished, status=rt.RUNNING))
                raise KeyboardInterrupt

        def finish(store, timeout):
            self.assertEqual(store.read_state()['attempt_id'], finished['attempt_id'])
            store.write_state(finished)
            return original_wait(store, timeout)

        with patch.object(orch, 'start', interrupt):
            self.assertEqual(self.execute()[0], 1)
        self.assertEqual(self.saved()['steps']['main']['status'], 'launching')
        with patch.object(rt.WorkerStore, 'check_liveness', lambda store: store.read_state()['status']), \
                patch.object(orch, 'wait_worker', side_effect=finish) as wait:
            code, run = self.execute()
        self.assertEqual(code, 0, run.last_output)
        wait.assert_called_once()
        self.assertEqual(len(self.launches), 4)

    def test_uncertain_worker_launch_is_never_repeated(self):
        start = orch.start

        def interrupt(store, data, **kwargs):
            if data['spec']['phase'].startswith('worker'):
                raise KeyboardInterrupt
            return start(store, data, **kwargs)

        with patch.object(orch, 'start', interrupt):
            self.assertEqual(self.execute()[0], 1)
        row = self.saved()['steps']['main']
        self.assertEqual(row['child_work']['status'], 'launching')
        self.assertTrue(row['worker_id'])
        with patch.object(orch, 'recover', side_effect=ValueError('uncertain launch')):
            code, run = self.execute()
        self.assertEqual(code, 1)
        self.assertIn('uncertain launch', run.last_output)
        self.assertEqual(len(self.launches), 1)

    def test_two_children_and_one_ordinary_step(self):
        self.barrier = threading.Barrier(3)
        self.replies['second'] = [batch('b.txt'), DONE]
        self.plan.update(max_parallel=3, steps=[self.step, dict(self.step, step_id='second'),
                                                self._pstep('ordinary', verify_cmd=['check'])])
        code, run = self.execute()
        self.assertEqual(code, 0, run.last_output)
        self.assertEqual(set(run.state['prediction']['worktrees']), {'main', 'second', 'ordinary'})
        self.assertEqual(self.run_verify.call_count, 5)


class ChildSteerTests(WorktreeTestBase):
    def setUp(self):
        super().setUp()
        isolated = patch.dict(os.environ, HOME=str(self.home), USERPROFILE=str(self.home),
                              GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM='1')
        isolated.start()
        self.addCleanup(isolated.stop)
        self.repo = self._git_repo()
        self.state = self.root / 'state.json'
        orch.ADAPTERS.update(claude=FakeAdapter, pi=FakeAdapter)
        script = self.root / 'worker.py'
        script.write_text(textwrap.dedent(r'''
            import json, re, sys, time
            from pathlib import Path
            root = Path(__file__).parent
            raw = sys.stdin.read()
            resumed = '--resume' in sys.argv
            def emit(obj):
                print(json.dumps(obj), flush=True)
            coordinator = 'JSON object' in raw or 'read-only coordinator' in raw
            if coordinator:
                tag, sid = 'main-child', 'main'
            else:
                tag = re.search(r'\[STEP_ID: ([^\]]+)\]', raw).group(1)
                sid = tag.split('-')[0]
            with (root / (sid + '.log')).open('a') as log:
                log.write(tag + '\n')
            if resumed:
                with (root / 'steered.log').open('a') as log:
                    log.write(tag + ':' + ('new' if 'NEW DIRECTION' in raw else 'plain') + '\n')
            if coordinator:
                emit({'kind': 'session', 'session_id': 'sess-' + tag})
                if not resumed and (root / 'hold-child').exists():
                    time.sleep(15)
                if 'Last round results' in raw:
                    answer = {'action': 'done', 'report': 'ready'}
                else:
                    answer = {'action': 'run', 'steps': [
                        {'title': 'Part', 'brief': 'Change a.txt', 'allow': ['a.txt']}]}
                emit({'kind': 'message', 'text': json.dumps(answer)})
                emit({'kind': 'completed'})
            else:
                emit({'kind': 'session', 'session_id': 'sess-' + tag})
                if not resumed and re.match(r'main-r\d+-s', tag) and (root / 'hold-worker').exists():
                    time.sleep(15)
                if '-rev' in tag:
                    body = 'Status: pass\nFindings: ' + tag
                else:
                    Path('a.txt').write_text(tag, encoding='utf-8')
                    body = 'Status: done\nVerification: pass'
                emit({'kind': 'message', 'text': 'ID: ' + tag + '\n' + body})
                emit({'kind': 'completed'})
        '''), encoding='utf-8')
        FakeAdapter.script = str(script)

    def saved(self):
        return json.loads(self.state.read_text(encoding='utf-8'))

    def plan(self):
        step = self._pstep('main', provider='claude', worker_provider='fake', child=True,
                           verify_cmd=['check'], review=True, review_provider='pi', allow=['a.txt'])
        return self._plan([step], self.repo)

    def run_with_steer(self, marker, ready):
        plan = self.plan()
        (self.root / marker).touch()
        with patch.object(orch, 'run_verify', return_value=(0, 'checked')):
            result = {}

            def target():
                with parallel_run._parallel_lock(self.state):
                    run = orch.ParallelRun(plan, self.state, 'test')
                    result['run'] = run
                    result['code'] = self._capture(run.execute)[0]

            thread = threading.Thread(target=target)
            thread.start()
            try:
                deadline = time.monotonic() + 10
                while time.monotonic() < deadline:
                    if ready():
                        break
                    time.sleep(.02)
                else:
                    self.fail('worker did not start')
                from liteorche import steer
                result['steer'] = steer.request_steer(self.state, 'NEW DIRECTION', 'main')
            finally:
                thread.join(timeout=20)
                self.assertFalse(thread.is_alive(), 'parallel run did not finish')
                self.launcher.wait_idle()
        return result

    def has_session(self, phase):
        try:
            saved = self.saved()
        except (OSError, ValueError):
            return False
        row = saved.get('steps', {}).get('main', {})
        if row.get('phase') != phase:
            return False
        worker = row.get('child_worker_id') if phase == 'child' else (
            row.get('child_work') or {}).get('worker_id')
        if not worker:
            return False
        store = rt.WorkerStore(None, saved['run_id'], worker)
        return bool(store.read_state().get('session_id'))

    def test_steer_child_coordinator_resumes_same_session(self):
        result = self.run_with_steer('hold-child', lambda: self.has_session('child'))
        self.assertEqual(result['code'], 0, result['run'].last_output)
        self.assertEqual(result['steer']['delivery'], 'delivered')
        self.assertEqual((self.root / 'steered.log').read_text().splitlines(),
                         ['main-child:new', 'main-child:plain'])
        self.assertEqual((self.root / 'main.log').read_text().splitlines().count('main-child'), 3)
        self.assertEqual(self.saved()['steps']['main']['steers'], ['NEW DIRECTION'])

    def test_steer_child_worker_resumes_same_session(self):
        result = self.run_with_steer('hold-worker', lambda: self.has_session('worker'))
        self.assertEqual(result['code'], 0, result['run'].last_output)
        self.assertEqual(result['steer']['delivery'], 'delivered')
        self.assertEqual((self.root / 'steered.log').read_text().splitlines(),
                         ['main-r1-s1:new', 'main-child:plain'])
        self.assertEqual(self.saved()['steps']['main']['child_results'][0]['status'], 'DONE')
