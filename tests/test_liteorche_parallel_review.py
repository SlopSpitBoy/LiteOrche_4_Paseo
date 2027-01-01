"""Parallel reviews use the sequential worker protocol inside each worktree."""

from concurrent.futures import wait
import datetime
import json
import os
from pathlib import Path
import sys
import textwrap
import threading
import time
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_liteorche_worktrees import FakeAdapter, WorktreeTestBase
from liteorche import api, cli, detach, orchestration as orch, parallel_run, runtime as rt, steer, watch


class ParallelReviewTests(WorktreeTestBase):
    def setUp(self):
        super().setUp()
        isolated = patch.dict(os.environ, HOME=str(self.home), USERPROFILE=str(self.home),
                              GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM='1')
        isolated.start()
        self.addCleanup(isolated.stop)
        self.repo = self._git_repo()
        self.state = self.root / 'state.json'
        orch.ADAPTERS['claude'] = FakeAdapter
        script = self.root / 'worker.py'
        script.write_text(textwrap.dedent(r'''
            import json, re, sys, time
            from pathlib import Path
            root = Path(__file__).parent
            raw = sys.stdin.read()
            tag = re.search(r'\[STEP_ID: ([^\]]+)\]', raw).group(1)
            sid = tag.split('-')[0]
            resumed = '--resume' in sys.argv
            def emit(obj):
                print(json.dumps(obj), flush=True)
            emitted = False
            if not resumed and tag in ('hold', 'hold1', 'hold2', 'holdrev-rev1',
                                       'holdfix-rev1', 'holdfix-fix1'):
                emit({'kind': 'session', 'session_id': 'sess-' + tag})
                emitted = True
            with (root / (sid + '.log')).open('a') as log:
                log.write(tag + '\n')
            if resumed:
                with (root / 'steered.log').open('a') as log:
                    log.write(tag + ':' + ('new' if 'NEW DIRECTION' in raw else 'plain') + '\n')
            if '-fix' in tag and 'NEW DIRECTION' in raw:
                with (root / 'fix-seen.log').open('a') as log:
                    log.write(tag + '\n')
            if not resumed and tag in ('hold', 'hold1', 'holdrev-rev1', 'holdfix-fix1'):
                time.sleep(15)
            if not resumed and tag == 'hold2':
                time.sleep(5)
            if (not resumed and tag in ('delayed', 'slow-rev1')
                    and not (root / 'resume').exists()):
                time.sleep(15)
            if tag == 'bad' and (root / 'concurrent').exists():
                deadline = time.monotonic() + 10
                while not (root / 'verified').exists():
                    assert time.monotonic() < deadline
                    time.sleep(.02)
            if '-rev' in tag:
                fail = sid == 'bad' or tag in ('fixme-rev1', 'twice-rev1', 'twice-rev2',
                                               'holdrev-rev1', 'holdfix-rev1')
                body = 'Status: ' + ('needs-fix' if fail else 'pass') + '\nFindings: ' + tag
            else:
                if tag == 'fixme-fix1' and (root / 'pause-fix').exists():
                    Path('step-fixme.txt').write_text('partial')
                    time.sleep(15)
                Path('step-' + sid + '.txt').write_text(tag)
                body = 'Status: done\nVerification: pass'
            if not emitted and tag in ('hold', 'hold1', 'hold2', 'holdrev-rev1',
                                       'holdfix-rev1', 'holdfix-fix1'):
                emit({'kind': 'session', 'session_id': 'sess-' + tag})
            emit({'kind': 'message', 'text': 'ID: ' + tag + '\n' + body})
            emit({'kind': 'completed'})
        '''), encoding='utf-8')
        FakeAdapter.script = str(script)

    def step(self, sid, **kwargs):
        kwargs.setdefault('verify_cmd', ['check'])
        return self._pstep(sid, review=True, review_provider='claude', **kwargs)

    def run_plan(self, plan):
        run = orch.ParallelRun(plan, self.state, 'review')
        code, _, _ = self._capture(run.execute)
        self.launcher.wait_idle()
        return code, run

    def saved(self):
        return json.loads(self.state.read_text(encoding='utf-8'))

    def test_concurrent_pass_fix_and_final_failure_json_watch_and_merge(self):
        (self.root / 'concurrent').touch()
        plan = self._plan([self.step(s) for s in ('ok', 'fixme', 'bad')], self.repo, max_parallel=3)
        verifying = threading.Lock()
        verified = []

        def verify(cmd, cwd, timeout, env, *, runner):
            self.assertTrue(verifying.acquire(blocking=False), 'overlapping verification')
            try:
                sid = env['LITEORCHE_STEP_ID']
                self.assertEqual(Path(env['LITEORCHE_WORKTREE_DIR']), Path(cwd))
                if not verified:
                    deadline = time.monotonic() + 6
                    while not all((self.root / (s + '.log')).exists() for s in ('ok', 'fixme', 'bad')):
                        self.assertLess(time.monotonic(), deadline)
                        time.sleep(.02)
                    self.assertEqual(self.saved()['steps']['bad']['status'], 'RUNNING')
                    (self.root / 'verified').touch()
                verified.append((Path(cwd) / ('step-' + sid + '.txt')).read_text())
                self.assertEqual(self.saved()['steps'][sid]['status'], 'VERIFYING')
                time.sleep(.05)
                return 0, 'checked'
            finally:
                verifying.release()

        with patch.object(orch, 'run_verify', side_effect=verify):
            code, out, err = self._capture(cli.main, ['run-parallel', '--plan', str(plan),
                                                     '--state', str(self.state), '--json'])
        self.assertEqual(code, 1, out + err)
        result = json.loads(out)['result']
        self.assertEqual([(s['status'], s['review_outcome']) for s in result['steps']],
                         [('DONE', 'pass'), ('DONE', 'pass'), ('FAILED', 'needs-fix')], result)
        self.assertEqual([w['role'] for w in result['steps'][1]['workers']],
                         ['impl', 'review', 'fix', 'rereview'])
        self.assertCountEqual(verified, ['ok', 'fixme', 'bad', 'fixme-fix1', 'bad-fix1', 'bad-fix2'])
        saved = self.saved()
        self.assertEqual(set(saved['prediction']['worktrees']), {'ok', 'fixme'})
        detach.record_path(self.state).write_text(json.dumps(dict(status='failed', command='run-parallel')))
        code, out, err = self._capture(cli.main, ['status', str(self.state), '--json'])
        self.assertEqual(code, 0, err)
        status = json.loads(out)['result']
        self.assertEqual([s['review_status'] for s in status['steps']], ['pass', 'pass', 'needs-fix'])
        self.assertIn('fixme DONE (review: pass)', detach.format_status(status))
        self.assertIn('bad FAILED (review: needs-fix)', detach.format_status(status))
        now = datetime.datetime.now(datetime.timezone.utc)
        workers = watch.collect(self.home, now, now, show_all=True)
        phases = {w['step']: (w['phase'], w['title'], w['branch']) for w in workers}
        for tag, phase in [('fixme', 'impl'), ('fixme-rev1', 'review'), ('fixme-fix1', 'fix'),
                           ('fixme-rev2', 'review')]:
            self.assertEqual(phases[tag], (phase, 'Task fixme', saved['steps']['fixme']['branch']))
        with self.assertRaises(api.LiteOrcheError):
            api.merge(self.state, approve=True, step_ids=['bad'])
        self.assertCountEqual(api.merge(self.state, approve=True)['merged_steps'], ['ok', 'fixme'])
        self.assertEqual((self.repo / 'step-fixme.txt').read_text(), 'fixme-fix1')

    def check_phase_limits(self, run):
        plan = dict(cwd=str(self.repo), steps=[self.step('fixme')])
        providers = []

        def budget(root, provider, windows):
            providers.append(provider)
            return ('budget reached' if len(providers) in (2, 4, 6) else ''), []

        with patch.object(orch.usage, 'check_budget', side_effect=budget), \
                patch.object(orch, 'run_verify', return_value=(0, '')) as verify:
            for phase in ('review', 'fix', 'rereview'):
                result = run(plan, self.state)
                self.assertEqual(result['status'], 'limit', result)
                self.assertEqual(self.saved()['steps']['fixme']['paused_phase'], phase)
            result = run(plan, self.state)
            self.assertEqual(result['status'], 'completed', result)
            self.assertEqual(verify.call_count, 2)
        self.assertEqual(providers, ['fake', 'claude', 'claude', 'fake', 'fake', 'claude', 'claude'])
        self.assertEqual((self.root / 'fixme.log').read_text().splitlines(),
                         ['fixme', 'fixme-rev1', 'fixme-fix1', 'fixme-rev2'])

    def test_verify_repair_limit_resume_and_review(self):
        plan = dict(cwd=str(self.repo), steps=[self.step('ok')])
        secret = 'private-check-token'

        def verify(cmd, cwd, timeout, env, *, runner):
            path = Path(cwd) / 'step-ok.txt'
            self.assertEqual(path.read_text(), 'ok')
            if len((self.root / 'ok.log').read_text().splitlines()) == 1:
                path.write_text('verifier edit')
                return 2, 'diagnostic ' + secret
            return 0, ''

        with patch.dict(os.environ, TEST_API_TOKEN=secret), \
                patch.object(orch.usage, 'check_budget', side_effect=[('', []), ('limit', []), ('', []), ('', [])]), \
                patch.object(orch, 'run_verify', side_effect=verify) as check:
            self.assertEqual(api.run_parallel(plan, self.state)['status'], 'limit')
            row = self.saved()['steps']['ok']
            self.assertNotIn(secret, row['verify_fix_pending'])
            self.assertIn('diagnostic', row['verify_fix_pending'])
            self.assertFalse(row.get('verify_fix_used'))
            self.assertEqual(api.run_parallel(plan, self.state)['status'], 'completed')
            self.assertEqual(check.call_count, 2)
        row = self.saved()['steps']['ok']
        self.assertTrue(row['verify_fix_used'])
        self.assertNotIn('verify_fix_pending', row)
        self.assertEqual(row['review_status'], 'pass')
        self.assertEqual((self.root / 'ok.log').read_text().splitlines(), ['ok', 'ok', 'ok-rev1'])

    def test_verify_repair_once_and_excluded_codes(self):
        codes = {'again': 1, 'missing': 127, 'signal': -15, 'cancel': 130, 'timeout': 124, 'plain': 1}
        steps = [self.step(s) for s in codes if s != 'plain']
        steps.append(self._pstep('plain', verify_cmd=['check']))
        plan = self._plan(steps, self.repo)

        def verify(cmd, cwd, timeout, env, *, runner):
            return codes[env['LITEORCHE_STEP_ID']], 'bad'

        with patch.object(orch, 'run_verify', side_effect=verify):
            self.run_plan(plan)
        rows = self.saved()['steps']
        self.assertEqual(rows['again']['status'], 'FAILED')
        for sid in codes:
            self.assertEqual((self.root / (sid + '.log')).read_text().splitlines(),
                             [sid] * (2 if sid == 'again' else 1))

    def test_unreviewed_parallel_verification_does_not_repair(self):
        plan = self._plan([self._pstep('plain', verify_cmd=['check'])], self.repo)
        with patch.object(orch, 'run_verify', return_value=(1, 'bad')) as verify:
            code, _ = self.run_plan(plan)
        self.assertEqual(code, 1)
        verify.assert_called_once()
        self.assertEqual((self.root / 'plain.log').read_text().splitlines(), ['plain'])

    def test_sequential_phase_limits(self):
        self.check_phase_limits(api.run)

    def test_parallel_phase_limits(self):
        self.check_phase_limits(api.run_parallel)

    def test_run_warnings_and_completion(self):
        self._git(self.repo, 'checkout', '-b', 'topic/sub')
        board = self.repo / 'workflow/branches/topic-sub/BOARD.md'
        board.parent.mkdir(parents=True)
        previous = 'Active: previous\nCompleted: older\n'
        board.write_text(previous)
        for run, sid in ((api.run, 'one'), (api.run_parallel, 'two')):
            plan = dict(cwd=str(self.repo), steps=[self._pstep(sid)])
            result = run(plan, self.root / (sid + '.json'))
            self.assertEqual(result['status'], 'completed')
            self.assertIn('no verify_cmd', result['output'])
            self.assertIn('previous run previous', result['output'])
            self.assertRegex(result['output'], 'NEXT: .*handoff-lite once')
            self.assertEqual(board.read_text(), previous)

    def test_quota_stops_new_work_but_finishes_fixes_then_merges_and_resumes(self):
        orch.ADAPTERS['codex'] = FakeAdapter
        plan = self._plan([self.step('fixme'), self._pstep('later', provider='codex'),
                           self.step('last')], self.repo, max_parallel=2, max_usage=75)
        good = dict(provider='fake', status='ok', remaining_percent=90)
        reviewer = dict(good, provider='claude')
        self.probes.side_effect = [[good, reviewer, dict(good, provider='codex', remaining_percent=25)],
                                   [good, reviewer, dict(good, provider='codex')]]
        args = ['run-parallel', '--plan', str(plan), '--state', str(self.state), '--json']
        with patch.object(orch, 'run_verify', return_value=(0, '')) as verify:
            code, out, err = self._capture(cli.main, args)
            self.assertEqual(code, 0, out + err)
            result = json.loads(out)['result']
            saved = self.saved()
            self.assertEqual((result['status'], saved['stop_reason']), ('limit', 'limit'))
            self.assertEqual(result['limit_reason'], saved['limit_reason'])
            self.assertIn('limit 75%', saved['limit_reason'])
            self.assertIn('STATUS: limit', result['output'])
            self.assertFalse(result['finished'])
            self.assertEqual([s['status'] for s in result['steps']], ['DONE', 'pending', 'pending'])
            self.assertEqual([w['step_id'] for w in saved['worktrees']], ['fixme'])
            self.assertEqual(saved['steps']['fixme']['review_status'], 'pass')
            self.assertEqual(verify.call_count, 2)
            self.probes.assert_called_once()
            self.assertEqual(detach._outcome(self.state, code), 'limit')
            code, out, err = self._capture(cli.main, ['status', str(self.state), '--json'])
            self.assertEqual(code, 0, err)
            self.assertEqual(json.loads(out)['result']['status'], 'limit')
            self.assertEqual(api.merge(self.state, approve=True)['merged_steps'], ['fixme'])
            code, out, err = self._capture(cli.main, args)
        self.assertEqual(code, 0, out + err)
        self.assertEqual(json.loads(out)['result']['status'], 'completed')
        self.assertEqual(self.probes.call_count, 2)
        self.assertNotIn('limit_reason', self.saved())
        self.assertNotEqual(self.saved().get('stop_reason'), 'limit')
        self.assertEqual((self.root / 'fixme.log').read_text().splitlines(),
                         ['fixme', 'fixme-rev1', 'fixme-fix1', 'fixme-rev2'])
        self.assertCountEqual(api.merge(self.state, approve=True)['merged_steps'], ['later', 'last'])

    def test_limit_preserves_failure_of_inflight_review_in_background_status(self):
        plan = self._plan([self.step('bad'), self._pstep('later', provider='codex')],
                          self.repo, fix_cycles=1)
        self.probes.return_value = [dict(provider='codex', status='ok', remaining_percent=5)]
        with patch.object(orch, 'run_verify', return_value=(0, '')):
            code, run = self.run_plan(plan)
        self.assertEqual(code, 1, run.last_output)
        outcome = detach._outcome(self.state, code)
        self.assertEqual(outcome, 'limit')
        detach.record_path(self.state).write_text(json.dumps(dict(status=outcome, exit_code=code)))
        status = detach.snapshot(self.state)
        self.assertEqual((status['status'], status['exit_code']), ('limit', 1))
        self.assertEqual([s['status'] for s in status['steps']], ['FAILED', 'pending'])

    def test_budget_is_checked_when_review_slot_opens_not_when_queued(self):
        plan = self._plan([self.step('ok'), self.step('later')], self.repo, max_parallel=1)

        def budget(root, provider, windows):
            if self.saved()['steps']['ok']['review_status'] == 'pass':
                return 'budget reached', []
            return '', []

        with patch.object(orch.usage, 'check_budget', side_effect=budget), \
                patch.object(orch, 'run_verify', return_value=(0, '')):
            code, run = self.run_plan(plan)
        self.assertEqual(code, 0, run.last_output)
        self.assertEqual(run.state['limit_reason'], 'budget reached')
        self.assertEqual(run.state['steps']['later']['status'], 'pending')
        self.assertFalse((self.root / 'later.log').exists())

    def test_interrupt_and_resume_every_worker_and_verification_in_two_cycles(self):
        plan = self._plan([self.step('twice')], self.repo, fix_cycles='until-pass')
        waited, verified = [], []
        wait = orch.Run.wait_worker

        def interrupt_worker(run, row, tag, timeout, step=None):
            wait(run, row, tag, timeout, step)
            if tag not in waited:
                waited.append(tag)
                raise KeyboardInterrupt

        def interrupt_verify(cmd, cwd, timeout, env, *, runner):
            content = (Path(cwd) / 'step-twice.txt').read_text()
            verified.append(content)
            if verified.count(content) == 1:
                raise KeyboardInterrupt
            return 0, 'checked'

        with patch.object(orch.Run, 'wait_worker', interrupt_worker), \
                patch.object(orch, 'run_verify', side_effect=interrupt_verify):
            for phase in ('impl', 'impl', 'review', 'fix', 'fix', 'rereview', 'fix', 'fix', 'rereview'):
                code, run = self.run_plan(plan)
                row = run.state['steps']['twice']
                self.assertEqual((code, row['phase'], row['error']), (1, phase, 'KeyboardInterrupt'))
                self.assertNotIn('twice', run.state['prediction']['worktrees'])
                with patch.object(detach, '_owner_held', return_value=True):
                    status = detach.snapshot(self.state, redact=True)
                self.assertIn('twice %s (%s)' % (row['status'], phase), detach.format_status(status))
                self.assertEqual(status['current'], ['twice'])
            code, run = self.run_plan(plan)
        self.assertEqual(code, 0, run.last_output)
        self.assertEqual(waited, ['twice', 'twice-rev1', 'twice-fix1', 'twice-rev2',
                                  'twice-fix2', 'twice-rev3'])
        self.assertEqual((self.root / 'twice.log').read_text().splitlines(), waited)
        self.assertEqual(verified, ['twice'] * 2 + ['twice-fix1'] * 2 + ['twice-fix2'] * 2)
        self.assertEqual(run.state['steps']['twice']['verify_done_phase'], 'fix-2')

    def test_coordinator_interrupt_stops_setup_and_verify_groups_then_resumes(self):
        child = textwrap.dedent('''
            import os, sys, time
            from pathlib import Path
            root = Path(sys.argv[1])
            sid = os.environ['LITEORCHE_STEP_ID']
            if sid == 'verify':
                Path('step-verify.txt').write_text('partial')
            (root / sid).touch()
            for _ in range(300):
                if (root / 'resume').exists():
                    (root / ('survived-' + sid)).touch()
                    break
                time.sleep(.05)
        ''')
        command = [sys.executable, '-c', textwrap.dedent('''
            import subprocess, sys
            from pathlib import Path
            if not (Path(sys.argv[1]) / 'resume').exists():
                subprocess.run([sys.executable, '-c', sys.argv[2], sys.argv[1]], check=True)
        '''), str(self.root), child]
        plan = self._plan([self.step('setup', setup_cmd=command, verify_cmd=command, timeout=12),
                           self.step('verify', verify_cmd=command, timeout=12)], self.repo, max_parallel=2)
        run = orch.ParallelRun(plan, self.state, 'review')

        def interrupt(futures, timeout):
            self.assertGreater(timeout, 0)
            self.assertLessEqual(timeout, 1)
            if (self.root / 'setup').exists() and (self.root / 'verify').exists():
                raise KeyboardInterrupt
            return wait(futures, timeout=timeout)

        with patch.object(parallel_run, 'wait', interrupt), self.assertRaises(KeyboardInterrupt):
            run.execute()
        rows = self.saved()['steps']
        self.assertFalse(rows['setup']['setup_done'])
        self.assertEqual(rows['verify']['status'], 'VERIFYING')
        self.assertFalse(rows['verify'].get('verify_sha256'))
        self.assertEqual([rows[s]['error'] for s in ('setup', 'verify')], ['KeyboardInterrupt'] * 2)
        (self.root / 'resume').touch()
        code, run = self.run_plan(plan)
        self.assertEqual(code, 0, run.last_output)
        self.assertTrue(run.state['steps']['setup']['setup_done'])
        self.assertEqual(run.state['steps']['verify']['verify_rc'], 0)
        self.assertFalse(list(self.root.glob('survived-*')))
        self.assertEqual((self.root / 'verify.log').read_text().splitlines(), ['verify', 'verify-rev1'])

    def test_command_timeouts_resume_but_reject_edits_between_attempts(self):
        command = [sys.executable, '-c', textwrap.dedent('''
            import os, sys, time
            from pathlib import Path
            if not Path(sys.argv[1]).exists():
                sid = os.environ['LITEORCHE_STEP_ID']
                Path('step-' + sid + '.txt').write_text('partial')
                time.sleep(10)
        '''), str(self.root / 'resume')]
        plan = self._plan([self.step('setup', setup_cmd=command, verify_cmd=command, timeout=2),
                           self.step('verify', verify_cmd=command, timeout=2)], self.repo)
        code, run = self.run_plan(plan)
        self.assertEqual(code, 124, run.last_output)
        rows = self.saved()['steps']
        self.assertEqual(rows['setup']['status'], 'pending')
        self.assertEqual(rows['verify']['verify_rc'], 124)
        self.assertFalse(rows['verify'].get('verify_sha256'))
        (Path(rows['verify']['worktree_path']) / 'step-verify.txt').write_text('external')
        (self.root / 'resume').touch()
        code, run = self.run_plan(plan)
        self.assertEqual(code, 1, run.last_output)
        self.assertEqual(run.state['steps']['setup']['status'], 'DONE')
        self.assertIn('changed after verification', run.state['steps']['verify']['error'])
        self.assertEqual(list(run.state['prediction']['worktrees']), ['setup'])

    def test_verifier_edits_are_checked_and_fingerprinted_in_mixed_plan(self):
        command = [sys.executable, '-c', textwrap.dedent('''
            import os
            from pathlib import Path
            sid = os.environ['LITEORCHE_STEP_ID']
            target = Path('step-' + sid + '.txt')
            target.write_text(target.read_text() + '-formatted')
            if sid == 'outside':
                Path('other.txt').write_text('outside')
        ''')]
        plan = self._plan([self.step('fixme', verify_cmd=command),
                           self._pstep('plain', verify_cmd=command),
                           self.step('outside', verify_cmd=command)], self.repo)
        code, run = self.run_plan(plan)
        self.assertEqual(code, 1, run.last_output)
        self.assertIn('UNEXPECTED', run.state['steps']['outside']['error'])
        for sid in ('fixme', 'plain'):
            row = run.state['steps'][sid]
            self.assertEqual(row['status'], 'DONE', run.last_output)
            self.assertEqual(row['verify_sha256'], run._worktree_fingerprint(row['worktree_path']))
        self.assertCountEqual(api.merge(self.state, approve=True)['merged_steps'], ['fixme', 'plain'])
        self.assertEqual((self.repo / 'step-fixme.txt').read_text(), 'fixme-fix1-formatted')
        self.assertEqual((self.repo / 'step-plain.txt').read_text(), 'plain-formatted')

    def test_slot_held_through_rereview_then_interrupt_allows_next_step(self):
        plan = self._plan([self.step('fixme'), self._pstep('next', verify_cmd=['check'])],
                          self.repo, max_parallel=1)
        wait = orch.Run.wait_worker

        def interrupt(run, row, tag, timeout, step=None):
            wait(run, row, tag, timeout, step)
            if tag == 'fixme-rev2':
                self.assertFalse((self.root / 'next.log').exists())
                raise KeyboardInterrupt

        with patch.object(orch, 'run_verify', return_value=(0, '')) as verify:
            with patch.object(orch.Run, 'wait_worker', interrupt):
                code, run = self.run_plan(plan)
            self.assertEqual(code, 1)
            self.assertEqual(run.state['steps']['fixme']['error'], 'KeyboardInterrupt')
            self.assertEqual(list(run.state['prediction']['worktrees']), ['next'])
            code, run = self.run_plan(plan)
        self.assertEqual(code, 0, run.last_output)
        self.assertEqual(verify.call_count, 3)

    def test_paused_review_releases_slot_and_resumes_without_relaunch(self):
        plan = self._plan([self.step('ask'), self._pstep('next', verify_cmd=['check'])],
                          self.repo, max_parallel=1)
        wait = orch.Run.wait_worker
        original = {}

        def pause(run, row, tag, timeout, step=None):
            if tag == 'ask-rev1':
                store = orch.recover(run.run_id, row)
                original.update(orch.wait_worker(store, timeout))
                store.write_state(dict(original, status=rt.WAITING_INPUT))
            wait(run, row, tag, timeout, step)

        with patch.object(orch, 'run_verify', return_value=(0, '')) as verify:
            with patch.object(orch.Run, 'wait_worker', pause):
                code, run = self.run_plan(plan)
            row = run.state['steps']['ask']
            self.assertEqual((code, row['status'], row['phase']), (1, 'NEEDS_INPUT', 'review'))
            self.assertEqual(run.state['steps']['next']['status'], 'DONE')
            self.assertEqual(list(run.state['prediction']['worktrees']), ['next'])
            now = datetime.datetime.now(datetime.timezone.utc)
            self.assertIn(('ask-rev1', 'waiting'), [(w['step'], w['label']) for w in
                                                   watch.collect(self.home, now, now, show_all=True)])
            orch.recover(run.run_id, row).write_state(original)
            code, run = self.run_plan(plan)
        self.assertEqual(code, 0, run.last_output)
        self.assertEqual(verify.call_count, 2)
        self.assertEqual((self.root / 'ask.log').read_text().splitlines(), ['ask', 'ask-rev1'])

    def _run_with_steer(self, plan, steer_step=None, steps=('hold',), message='NEW DIRECTION'):
        with patch.object(orch, 'run_verify', return_value=(0, '')):
            result = {}

            def target():
                with parallel_run._parallel_lock(self.state):
                    run = orch.ParallelRun(plan, self.state, 'review')
                    result['run'] = run
                    result['code'] = self._capture(run.execute)[0]

            thread = threading.Thread(target=target)
            thread.start()
            try:
                deadline = time.monotonic() + 10
                while time.monotonic() < deadline:
                    if all((self.root / (sid + '.log')).exists() and
                           (self.root / (sid + '.log')).read_text().strip()
                           for sid in steps):
                        break
                    time.sleep(.02)
                else:
                    self.fail('workers did not start')
                deadline = time.monotonic() + 10
                while time.monotonic() < deadline:
                    if self._workers_have_sessions(steps):
                        break
                    time.sleep(.02)
                else:
                    self.fail('workers did not report a session')
                result['steer'] = steer.request_steer(self.state, message, steer_step)
            finally:
                thread.join(timeout=15)
                self.assertFalse(thread.is_alive(), 'parallel run did not finish')
                self.launcher.wait_idle()
        return result

    def _workers_have_sessions(self, steps):
        try:
            saved = self.saved()
        except (OSError, ValueError):
            return False
        for sid in steps:
            row = saved.get('steps', {}).get(sid, {})
            worker = row.get('impl_worker_id')
            if not worker:
                return False
            store = rt.WorkerStore(None, saved['run_id'], worker)
            if not store.read_state().get('session_id'):
                return False
        return True

    def test_steer_parallel_implementation_worker_only_selected_step(self):
        plan = self._plan([self.step('hold'), self.step('hold2')], self.repo,
                          max_parallel=2)
        result = self._run_with_steer(plan, steer_step='hold', steps=('hold', 'hold2'))
        self.assertEqual(result['code'], 0, result['run'].last_output)
        self.assertEqual(result['steer']['delivery'], 'delivered')
        self.assertEqual(result['steer']['step_id'], 'hold')
        self.assertEqual((self.root / 'steered.log').read_text().splitlines(),
                         ['hold:new'])
        self.assertEqual(self.saved()['steps']['hold']['steers'], ['NEW DIRECTION'])
        self.assertEqual(self.saved()['steps']['hold2']['steers'], [])
        self.assertEqual((self.root / 'hold.log').read_text().splitlines(),
                         ['hold', 'hold', 'hold-rev1'])
        self.assertEqual((self.root / 'hold2.log').read_text().splitlines(),
                         ['hold2', 'hold2-rev1'])

    def test_steer_parallel_implementation_workers_all_running(self):
        plan = self._plan([self.step('hold1'), self.step('hold2')], self.repo,
                          max_parallel=2)
        result = self._run_with_steer(plan, steps=('hold1', 'hold2'))
        self.assertEqual(result['code'], 0, result['run'].last_output)
        self.assertEqual(result['steer']['delivery'], 'delivered')
        self.assertEqual({item['step_id'] for item in result['steer']['deliveries']},
                         {'hold1', 'hold2'})
        self.assertCountEqual((self.root / 'steered.log').read_text().splitlines(),
                              ['hold1:new', 'hold2:new'])
        saved = self.saved()
        for sid in ('hold1', 'hold2'):
            self.assertEqual(saved['steps'][sid]['steers'], ['NEW DIRECTION'])

    def test_steer_parallel_non_reviewed_implementation_worker(self):
        plan = self._plan([self._pstep('hold')], self.repo)
        result = self._run_with_steer(plan, steps=('hold',))
        self.assertEqual(result['code'], 0, result['run'].last_output)
        self.assertEqual(result['steer']['delivery'], 'delivered')
        self.assertEqual((self.root / 'steered.log').read_text().splitlines(),
                         ['hold:new'])
        self.assertEqual(self.saved()['steps']['hold']['steers'], ['NEW DIRECTION'])

    def test_steer_parallel_refuses_non_steerable_phase(self):
        plan = self._plan([self.step('ok')], self.repo)
        run = orch.ParallelRun(plan, self.state, 'review')
        run.state['steps']['ok'].update(status='RUNNING', phase='verify')
        run.save()
        with self.assertRaisesRegex(steer.Refused, 'only implementation, fix, review and child'):
            steer.request_steer(self.state, 'Change the implementation', 'ok')

    def _steer_parallel_phase(self, plan, sid, tag, phase, message='NEW DIRECTION'):
        with patch.object(orch, 'run_verify', return_value=(0, '')):
            result = {}

            def target():
                with parallel_run._parallel_lock(self.state):
                    run = orch.ParallelRun(plan, self.state, 'review')
                    result['run'] = run
                    result['code'] = self._capture(run.execute)[0]

            thread = threading.Thread(target=target)
            thread.start()
            try:
                log = self.root / (sid + '.log')
                deadline = time.monotonic() + 10
                while time.monotonic() < deadline:
                    if (log.exists() and tag in log.read_text().splitlines()
                            and self._phase_worker_has_session(sid, phase)):
                        break
                    time.sleep(.02)
                else:
                    self.fail('worker did not start')
                result['steer'] = steer.request_steer(self.state, message, sid)
            finally:
                thread.join(timeout=15)
                self.assertFalse(thread.is_alive(), 'parallel run did not finish')
                self.launcher.wait_idle()
        return result

    def _phase_worker_has_session(self, sid, phase):
        try:
            saved = self.saved()
        except (OSError, ValueError):
            return False
        row = saved.get('steps', {}).get(sid, {})
        if row.get('phase') != phase:
            return False
        worker = row.get(phase + '_worker_id')
        if not worker:
            return False
        store = rt.WorkerStore(None, saved['run_id'], worker)
        return bool(store.read_state().get('session_id'))

    def test_steer_parallel_review_worker_adds_criteria_and_next_fix(self):
        plan = self._plan([self.step('holdrev')], self.repo)
        result = self._steer_parallel_phase(plan, 'holdrev', 'holdrev-rev1', 'review')
        self.assertEqual(result['code'], 0, result['run'].last_output)
        self.assertEqual(result['steer']['delivery'], 'delivered')
        self.assertEqual((self.root / 'steered.log').read_text().splitlines(),
                         ['holdrev-rev1:new', 'holdrev-rev2:new'])
        row = self.saved()['steps']['holdrev']
        self.assertEqual(row['steers'], ['NEW DIRECTION'])
        self.assertEqual((self.root / 'fix-seen.log').read_text().splitlines(),
                         ['holdrev-fix1'])

    def test_steer_parallel_fix_worker_resumes_same_session(self):
        plan = self._plan([self.step('holdfix')], self.repo)
        result = self._steer_parallel_phase(plan, 'holdfix', 'holdfix-fix1', 'fix')
        self.assertEqual(result['code'], 0, result['run'].last_output)
        self.assertEqual(result['steer']['delivery'], 'delivered')
        self.assertEqual((self.root / 'steered.log').read_text().splitlines(),
                         ['holdfix-fix1:new', 'holdfix-rev2:new'])
        self.assertEqual(self.saved()['steps']['holdfix']['steers'], ['NEW DIRECTION'])
        self.assertEqual((self.root / 'holdfix.log').read_text().splitlines().count(
            'holdfix-fix1'), 2)

    def test_partial_fix_retry_survives_quota_pause(self):
        plan = self._plan([self.step('fixme', timeout=2)], self.repo)
        marker = self.root / 'pause-fix'
        marker.touch()
        with patch.object(orch, 'run_verify', return_value=(0, '')):
            code, run = self.run_plan(plan)
            self.assertEqual(code, 124, run.last_output)
            row = self.saved()['steps']['fixme']
            retry = row['retry_worker']
            self.assertNotEqual(retry, row['verify_sha256'])
            marker.unlink()
            self.probes.return_value = [dict(provider='fake', status='ok', remaining_percent=5)]
            code, run = self.run_plan(plan)
            row = self.saved()['steps']['fixme']
            self.assertEqual((code, row['status'], row['paused_phase']), (0, 'limit', 'fix'))
            self.assertEqual(row['retry_worker'], retry)
            self.probes.return_value = []
            code, run = self.run_plan(plan)
        self.assertEqual(code, 0, run.last_output)
        row = self.saved()['steps']['fixme']
        self.assertEqual(row['status'], 'DONE')
        self.assertNotIn('retry_worker', row)
        self.assertEqual((self.root / 'fixme.log').read_text().splitlines(),
                         ['fixme', 'fixme-rev1', 'fixme-fix1', 'fixme-fix1', 'fixme-rev2'])

    def test_timed_out_implementation_checks_quota_before_retry(self):
        plan = self._plan([self.step('delayed', timeout=2)], self.repo)
        code, run = self.run_plan(plan)
        self.assertEqual(code, 124, run.last_output)
        retry = self.saved()['steps']['delayed']['retry_worker']
        (self.root / 'resume').touch()
        self.probes.return_value = [dict(provider='fake', status='ok', remaining_percent=5)]
        with patch.object(orch, 'run_verify', return_value=(0, '')):
            code, run = self.run_plan(plan)
            row = self.saved()['steps']['delayed']
            self.assertEqual((code, row['status']), (0, 'limit'), run.last_output)
            self.assertEqual(row['retry_worker'], retry)
            self.assertEqual((self.root / 'delayed.log').read_text().splitlines(), ['delayed'])
            self.probes.return_value = []
            code, run = self.run_plan(plan)
        self.assertEqual(code, 0, run.last_output)
        self.assertEqual(run.state['steps']['delayed']['status'], 'DONE')
        self.assertNotIn('retry_worker', self.saved()['steps']['delayed'])

    def test_timeout_and_verify_timeout_leave_other_step_mergeable_and_resume(self):
        plan = self._plan([self.step('slow', timeout=2), self.step('fixme'), self.step('ok')],
                          self.repo, max_parallel=1)
        with patch.object(orch, 'run_verify', side_effect=[(0, ''), (0, ''), (124, 'timeout'), (0, '')]):
            code, run = self.run_plan(plan)
        self.assertEqual(code, 124, run.last_output)
        self.assertEqual(list(run.state['prediction']['worktrees']), ['ok'])
        (self.root / 'resume').touch()
        with patch.object(orch, 'run_verify', return_value=(0, '')) as verify:
            code, run = self.run_plan(plan)
        self.assertEqual(code, 0, run.last_output)
        self.assertEqual(verify.call_count, 1)
        self.assertEqual((self.root / 'slow.log').read_text().splitlines(), ['slow', 'slow-rev1', 'slow-rev1'])

    def test_drift_after_fix_verification_is_not_reverified_or_merged(self):
        plan = self._plan([self.step('fixme')], self.repo)
        with patch.object(orch, 'run_verify', return_value=(0, '')) as verify, \
                patch.object(orch.Run, 'start_rereview', side_effect=KeyboardInterrupt):
            code, run = self.run_plan(plan)
        self.assertEqual((code, verify.call_count), (1, 2))
        row = run.state['steps']['fixme']
        self.assertEqual(row['verify_sha256'], run._worktree_fingerprint(row['worktree_path']))
        (Path(row['worktree_path']) / 'step-fixme.txt').write_text('external')
        with patch.object(orch, 'run_verify') as verify:
            code, run = self.run_plan(plan)
        verify.assert_not_called()
        self.assertEqual(code, 1)
        self.assertIn('changed after verification', run.state['steps']['fixme']['error'])
        with self.assertRaises(api.LiteOrcheError):
            api.merge(self.state, approve=True)

    def test_merge_refuses_missing_review_and_external_changes_after_pass(self):
        plan = self._plan([self.step('fixme')], self.repo)
        with patch.object(orch, 'run_verify', return_value=(0, '')):
            code, run = self.run_plan(plan)
        self.assertEqual(code, 0, run.last_output)
        row = run.state['steps']['fixme']
        row['review_status'] = ''
        run.save()
        with self.assertRaisesRegex(api.LiteOrcheError, 'passed review'):
            api.merge(self.state, approve=True)
        row['review_status'] = 'pass'
        run.save()
        (Path(row['worktree_path']) / 'step-fixme.txt').write_text('external')
        with self.assertRaisesRegex(api.LiteOrcheError, 'Drift'):
            api.merge(self.state, approve=True)
        code, run = self.run_plan(plan)
        self.assertEqual(code, 1)
        self.assertIn('changed after verification', run.state['steps']['fixme']['error'])

    def test_legacy_parallel_verified_implementation_still_requires_review(self):
        plan = self._plan([self._pstep('ok', verify_cmd=['check'])], self.repo)
        with patch.object(orch, 'run_verify', return_value=(0, '')):
            self.assertEqual(self.run_plan(plan)[0], 0)
        legacy = self.saved()
        self.assertNotIn('review_required', legacy['steps']['ok'])
        plan = self._plan([self.step('ok')], self.repo)
        legacy['plan_sha256'] = orch.ParallelRun(plan, self.root / 'unused').plan_digest
        self.state.write_text(json.dumps(legacy), encoding='utf-8')
        with patch.object(orch, 'run_verify') as verify:
            code, run = self.run_plan(plan)
        self.assertEqual(code, 0, run.last_output)
        verify.assert_not_called()
        self.assertEqual((self.root / 'ok.log').read_text().splitlines(), ['ok', 'ok-rev1'])
        self.assertEqual(run.state['steps']['ok']['review_status'], 'pass')

    def test_review_validation_and_saved_cycle_limit(self):
        plan = dict(cwd=str(self.repo), steps=[self.step('ok')])
        with self.assertRaisesRegex(orch.RunError, 'review_provider'):
            orch.ParallelRun(dict(plan, steps=[self._pstep('ok', review=True)]), self.state)
        for bad in (False, 0, 'until-agreed', '2', 2.0, None):
            with self.assertRaisesRegex(orch.ProfileError, 'fix_cycles'):
                orch.ParallelRun(dict(plan, fix_cycles=bad), self.state)
        (self.home / 'profiles.json').write_text(json.dumps({'settings': {'fix_cycles': 3}}))
        run = orch.ParallelRun(plan, self.state)
        self.assertEqual(run.state['fix_cycles'], 3)
        run.save()
        (self.home / 'profiles.json').unlink()
        self.assertEqual(orch.ParallelRun(plan, self.state).state['fix_cycles'], 3)
