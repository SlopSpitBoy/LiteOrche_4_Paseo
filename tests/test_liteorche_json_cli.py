"""--json envelope for ask, inspect, approve, wait, reply and cancel."""

from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
import json
import os
from pathlib import Path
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
    from liteorche import cli, supervisor
    from liteorche.providers.base import Capabilities, Event
finally:
    sys.path.pop(0)

ASK = ['ask', '--run-id', 'r', '--provider', 'codex', '--question']
APPROVE = ['approve', 'w', '--attempt-id', 'a', '--request-id', 'p', '--decision', 'deny']


class LiveAdapter:
    name = 'fake'
    capabilities = Capabilities(supports_live_permission=True, approval_scope='command')

    def parse_line(self, line):
        data = json.loads(line)
        return [Event(data.pop('type'), data)]

    def format_permission_response(self, req_id, decision, updated_input=None):
        return decision


# Asks once per argument; each request is left to expire unless approved.
# A trailing "+" makes the worker stay alive until that request is allowed.
LIVE_WORKER = """
import json, sys
for request_id in sys.argv[1:]:
    print(json.dumps({'type': 'PERMISSION_REQUEST', 'request_id': request_id.rstrip('+')}),
          flush=True)
    answer = sys.stdin.readline().strip()
    if request_id.endswith('+') and answer != 'allow':
        sys.exit(1)
"""


class JsonCliTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        env = patch.dict(os.environ, LITEORCHE_HOME=str(self.root))
        env.start()
        self.addCleanup(env.stop)

    def mock(self, module, name, **kwargs):
        target = patch.object(module, name, **kwargs)
        self.addCleanup(target.stop)
        return target.start()

    def worker(self, status, **state):
        store = cli.rt.WorkerStore(None, 'r', 'w')
        store.write_state(dict(status=status, attempt_id='a', **state))
        return store

    def pending(self, request):
        store = self.worker(cli.rt.RETRY_WITH_APPROVAL, started_at='2000')
        store.append_event({'type': 'PERMISSION_DENIED', 'ts': '2001',
                            'data': {'req_id': 'p', 'request': request}})
        return store

    def dispatched(self, status, **state):
        def dispatch(run_id, spec, prompt, row, save):
            self.worker(status, **state)
            row['worker_id'] = 'w'
            return 'w'
        return self.mock(cli.engine, 'dispatch', side_effect=dispatch)

    def invoke(self, *args, code=0):
        out, err = StringIO(), StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            result = cli.main(list(args))
        self.assertEqual(result, code, err.getvalue())
        self.assertEqual(out.getvalue().count('\n'), 1)
        data = json.loads(out.getvalue())
        self.assertEqual(set(data), {'schema_version', 'ok', 'command', 'exit_code',
                                     'result', 'error'})
        self.assertEqual((data['schema_version'], data['ok'], data['command'], data['exit_code']),
                         (1, code == 0, args[0], code))
        self.assertEqual(data['error'] is None, code == 0)
        return data

    def test_status_overview_json_redacts_recent_runs_and_workers(self):
        expected = {'mode': 'overview', 'runs': [], 'workers': []}
        self.assertEqual(self.invoke('status', '--json')['result'], expected)
        secret = 'example-private-value'
        state = self.root / 'state.json'
        detach = cli.detach
        detach.atomic_write_json(state, {'steps': {'s': {'status': 'FAILED', 'error': secret}}})
        detach.atomic_write_json(detach.record_path(state), {'status': 'failed', 'command': 'run'})
        detach._remember_state(state)
        self.worker(cli.rt.RUNNING, provider=secret)
        with patch.dict(os.environ, API_TOKEN=secret):
            data = self.invoke('status', '--json')['result']
        self.assertEqual(data['mode'], 'overview')
        self.assertEqual(data['runs'][0]['steps'][0]['status'], 'FAILED')
        self.assertEqual(data['workers'][0]['worker_id'], 'w')
        self.assertNotIn(secret, json.dumps(data))

    def test_positional_ask_and_debate_generate_run_ids(self):
        ask = self.mock(cli.api, 'ask', return_value={'status': cli.rt.COMPLETED,
                                                     'timed_out': False, 'reply': 'ok'})
        debate = self.mock(cli.api, 'debate', return_value={'rounds': []})
        for name, provider, handler in (('ask', 'codex', ask),
                                         ('debate', 'codex,claude', debate)):
            with self.subTest(name=name):
                self.invoke(name, provider, 'question?', '-t', 'low', '--json')
                self.assertEqual(handler.call_args.args[0], 'question?')
                self.assertEqual(handler.call_args.kwargs['thinking'], 'low')
                self.assertRegex(handler.call_args.kwargs['run_id'], r'^r\d{14}-[0-9a-f]{4}$')
        ask.assert_called_once()
        self.assertEqual(ask.call_args.kwargs['provider'], 'codex')
        self.assertEqual(debate.call_args.args[1], 'codex,claude')
        error = self.invoke('ask', 'codex', 'question?', '-p', 'claude', '--json', code=2)
        self.assertEqual(error['error']['code'], 'invalid_request')
        self.invoke('ask', '-p', 'codex', '-q', 'question?', '--json')

    def test_short_approve_discovers_pending_ids(self):
        approve = self.mock(cli.api, 'approve', return_value={'approved': True})
        error = self.invoke('approve', 'w', 'allow', '--json', code=2)
        self.assertEqual(error['error']['code'], 'invalid_request')
        self.pending({})
        self.invoke('approve', 'w', 'allow', '--json')
        approve.assert_called_once_with('w', 'a', 'p', 'allow', None)
        self.invoke('approve', 'w', 'allow', '--attempt-id', 'other', '--json', code=2)
        approve.assert_called_once()

    def test_steer_accepts_short_message_flag(self):
        state = self.root / 'state.json'
        steer = self.mock(cli.steer, 'request_steer', return_value={'delivery': 'queued'})
        result = self.invoke('steer', str(state), '-m', 'new instruction', '--json')['result']
        self.assertEqual(result, {'delivery': 'queued'})
        steer.assert_called_once_with(state, 'new instruction', None)

    def test_steer_replace_flag(self):
        state = self.root / 'state.json'
        steer = self.mock(cli.steer, 'request_steer', return_value={'delivery': 'queued'})
        result = self.invoke('steer', str(state), '-m', 'new instruction', '--replace',
                             '--json')['result']
        self.assertEqual(result, {'delivery': 'queued'})
        steer.assert_called_once_with(state, 'new instruction', None, replace=True)

    def test_inspect_and_wait_states(self):
        self.worker(cli.rt.COMPLETED)
        for command in ('inspect', 'wait'):
            self.assertEqual(self.invoke(command, '--json', 'w')['result']['status'], 'COMPLETED')
        cli.rt.WorkerStore(None, 'r', 'w').state_path.unlink()
        self.worker(cli.rt.FAILED)
        data = self.invoke('wait', 'w', '--json', code=1)
        self.assertEqual(data['error']['code'], 'worker_failed')
        self.mock(cli, 'wait_worker', side_effect=TimeoutError)
        data = self.invoke('wait', 'w', '--json', code=124)
        self.assertTrue(data['result']['timed_out'])
        self.assertEqual(data['error']['code'], 'timeout')

    def test_pending_approval_is_complete_and_untruncated(self):
        request = {'tool_name': 'bash', 'tool_input': {'cmd': 'é' * 5000}}
        self.pending(request)
        expected = dict(worker_id='w', attempt_id='a', request_id='p', request=request)
        for command, code in (('inspect', 0), ('wait', 1)):
            pending = self.invoke(command, 'w', '--json', code=code)['result']['pending']
            self.assertEqual({key: pending[key] for key in expected}, expected)
        self.dispatched(cli.rt.FAILED)
        self.assertEqual(self.invoke(*ASK, 'q', '--json', code=1)['result']['worker_id'], 'w')

    def test_approve_and_cancel(self):
        self.pending({})
        approve = self.mock(cli.engine, 'approve')
        approve.side_effect = lambda *args, out: out('note')
        result = self.invoke(*APPROVE, '--json')['result']
        self.assertEqual(result['messages'], ['note'])
        self.assertEqual(result['pending']['request_id'], 'p')
        self.assertEqual(self.invoke('cancel', 'w', '--json')['result']['status'], 'CANCELLED')

    def test_reply(self):
        self.worker(cli.rt.COMPLETED)
        self.mock(cli.engine, 'extract_reply', return_value='x' * 5000 + '\ud800 é')
        text = self.invoke('reply', 'w', '--json')['result']['reply']
        self.assertEqual(text, 'x' * 5000 + '\ufffd é')
        data = self.invoke('reply', 'w', '--expect', 's', '--json', code=2)
        self.assertEqual(data['error']['code'], 'reply_invalid')
        self.assertFalse(data['result']['valid'])

    def test_ask_outcomes(self):
        self.mock(cli.engine, 'archive_quietly')
        extract = self.mock(cli.engine, 'extract_reply', return_value='é' * 3000)
        self.dispatched(cli.rt.COMPLETED)
        self.assertEqual(self.invoke(*ASK, 'q', '--json')['result']['reply'], 'é' * 3000)
        extract.return_value = ' '
        data = self.invoke(*ASK, 'q', '--json', code=1)
        self.assertEqual((data['error']['code'], data['result']['worker_id']), ('empty_reply', 'w'))
        self.mock(cli, 'wait_worker', side_effect=TimeoutError)
        self.assertEqual(self.invoke(*ASK, 'q', '--json', code=124)['result']['worker_id'], 'w')

    def test_ask_exception_after_launch_keeps_worker_id(self):
        def dispatch(run_id, spec, prompt, row, save):
            row['worker_id'] = 'w'
            raise TimeoutError('not ready')
        self.mock(cli.engine, 'dispatch', side_effect=dispatch)
        data = self.invoke(*ASK, 'q', '--json', code=124)
        self.assertEqual(data['result'], {'worker_id': 'w'})

    def test_errors(self):
        for argv in (['inspect', 'nobody'], ['wait', 'nobody'], ['reply', 'nobody'],
                     ['cancel', 'nobody'], APPROVE, ASK + [' '], ASK + ['@/no/such/file']):
            with self.subTest(argv=argv):
                self.invoke(*argv, '--json', code=2)
        lookup = self.mock(cli.engine, 'lookup', side_effect=OSError('disk'))
        self.assertEqual(self.invoke('inspect', 'w', '--json', code=2)['error'],
                         {'code': 'os_error', 'message': 'disk'})
        lookup.side_effect = ValueError('\udcff')
        self.assertEqual(self.invoke('inspect', 'w', '--json', code=2)['error']['message'],
                         '\ufffd')

    def test_argument_errors(self):
        for argv in (['ask', '--json'], ['ask', '--question', '--json'],
                     ['wait', 'w', '--timeout', 'bad', '--json'], ['inspect', '--json'],
                     ['cancel', '--json', 'w', 'extra'], ['approve', 'w', '--json'],
                     ['reply', 'w', '--kind', 'bad', '--json'], ['inspect', 'w', '--json=1']):
            with self.subTest(argv=argv):
                self.assertEqual(self.invoke(*argv, code=2)['error']['code'], 'usage')

    def test_json_before_subcommand_is_a_json_error(self):
        for argv in (['--json', 'inspect', 'w'], ['--json', 'wait', 'w', '--json']):
            with self.subTest(argv=argv):
                out, err = StringIO(), StringIO()
                with redirect_stdout(out), redirect_stderr(err):
                    self.assertEqual(cli.main(argv), 2)
                data = json.loads(out.getvalue())
                self.assertEqual((data['command'], data['exit_code'], data['error']['code']),
                                 (argv[1], 2, 'usage'))

    def text(self, *args):
        out = StringIO()
        with redirect_stdout(out):
            code = cli.main(list(args))
        return code, out.getvalue()

    def test_answered_live_request_is_not_offered(self):
        store = self.worker(cli.rt.WAITING_PERMISSION)
        # Hold the worker lock so the state is not reported as crashed.
        lock = cli.engine.acquire_lock(store.lock_path)
        self.addCleanup(lock.close)
        store.write_permission_request('p', {'tool_name': 'bash'})
        self.assertEqual(self.invoke('inspect', 'w', '--json')['result']['pending']['request_id'],
                         'p')
        store.write_permission_response('p', 'allow', attempt_id='a')
        for step in ('recorded', 'consumed'):
            with self.subTest(step=step):
                if step == 'consumed':
                    store.consume_permission_response('p')
                for command, code in (('inspect', 0), ('wait', 1)):
                    data = self.invoke(command, 'w', '--json', code=code)
                    self.assertIsNone(data['result']['pending'])
                    self.assertEqual(data['result']['attempt_id'], 'a')
                    if code:
                        self.assertEqual(data['error']['code'], 'approval_submitted')
                self.assertNotIn('WAITING_INPUT', self.text('inspect', 'w')[1])

    def test_answered_retry_request_is_not_offered(self):
        store = self.pending({})
        (store.control_dir / 'retry-a').write_text('b', encoding='utf-8')
        self.assertIsNone(self.invoke('inspect', 'w', '--json')['result']['pending'])
        self.assertNotIn('WAITING_INPUT', self.text('inspect', 'w')[1])

    def test_worker_completing_after_an_observed_approval_wait(self):
        self.worker(cli.rt.COMPLETED)
        self.mock(cli, 'wait_worker', return_value={
            'status': cli.rt.WAITING_PERMISSION, 'attempt_id': 'a'})
        code, out = self.text('wait', 'w')
        self.assertEqual(code, 1)
        self.assertTrue(out.startswith('status: COMPLETED '), out)
        data = self.invoke('wait', 'w', '--json', code=1)
        self.assertEqual((data['result']['status'], data['result']['pending'],
                          data['error']['code']),
                         (cli.rt.WAITING_PERMISSION, None, 'approval_unavailable'))
        store = cli.rt.WorkerStore(None, 'r', 'w')
        (store.control_dir / 'a').mkdir()
        (store.control_dir / 'a' / 'perm-p.res.json').write_text('{}', encoding='utf-8')
        cli.wait_worker.return_value['permission_request_id'] = 'p'
        self.assertEqual(self.invoke('wait', 'w', '--json', code=1)['error']['code'],
                         'approval_submitted')

    def test_status_and_request_come_from_one_snapshot(self):
        self.pending({})
        read = cli.engine.pending_permission

        def complete_while_reading(store, state):
            pending = read(store, state)
            store.state_path.unlink()
            self.worker(cli.rt.COMPLETED)
            return pending
        self.mock(cli.engine, 'pending_permission', side_effect=complete_while_reading)
        result = self.invoke('inspect', 'w', '--json')['result']
        self.assertEqual((result['status'], result['pending']), (cli.rt.COMPLETED, None))

    def supervise(self, *requests):
        store = cli.rt.WorkerStore(None, 'r', 'w')
        thread = threading.Thread(target=supervisor.run_supervisor, daemon=True, args=(
            store, LiveAdapter(), [sys.executable, '-c', LIVE_WORKER, *requests], None,
            str(self.root), 'a'), kwargs=dict(live_permission=True, permission_timeout=2,
                                              poll_interval=0.02))
        thread.start()
        self.addCleanup(thread.join, 30)
        return store, thread

    def await_request(self, store, request_id):
        deadline = time.monotonic() + 20
        while True:
            state = store.read_state()
            if (state.get('status'), state.get('permission_request_id')) == (
                    cli.rt.WAITING_PERMISSION, request_id):
                return
            self.assertLess(time.monotonic(), deadline, state)
            time.sleep(0.02)

    def check_only_current_is_offered(self, *requests):
        self.mock(cli.engine, 'ADAPTERS', new={'fake': LiveAdapter})
        self.mock(cli.engine, 'config', return_value={'provider_name': 'fake', 'spec': {}})
        store, thread = self.supervise(*requests)
        current = requests[-1]
        self.await_request(store, current)
        data = self.invoke('wait', 'w', '--json', code=1)
        self.assertEqual(data['result']['pending']['request_id'], current)
        self.assertIn('--request-id ' + current + ' ', self.text('inspect', 'w')[1])
        approve = ['approve', 'w', '--attempt-id', 'a', '--decision', 'allow', '--request-id']
        for expired in requests[:-1]:
            data = self.invoke(*approve, expired, '--json', code=2)
            self.assertEqual(data['error']['message'], 'Permission request mismatch')
            with self.assertRaisesRegex(ValueError, 'expired'):
                store.write_permission_response(expired, 'allow', attempt_id='a',
                                                reject_expired=True)
        self.invoke(*approve, current, '--json')
        thread.join(30)
        # An expired request still leads to a retry, where it stays rejected.
        self.assertEqual(store.read_state()['status'], cli.rt.RETRY_WITH_APPROVAL)

    def test_expired_then_new_request(self):
        self.check_only_current_is_offered('p1', 'p2')

    def test_several_expired_requests(self):
        self.check_only_current_is_offered('p1', 'p2', 'p3')

    def test_approving_a_request_that_just_expired_is_rejected(self):
        self.mock(cli.engine, 'ADAPTERS', new={'fake': LiveAdapter})
        self.mock(cli.engine, 'config', return_value={'provider_name': 'fake', 'spec': {}})
        store = self.worker(cli.rt.WAITING_PERMISSION, permission_request_id='p')
        lock = cli.engine.acquire_lock(store.lock_path)
        self.addCleanup(lock.close)
        store.write_permission_request('p', {})
        # The supervisor expired it but has not moved on yet.
        self.assertTrue(store.expire_permission('p'))
        self.assertIsNone(self.invoke('inspect', 'w', '--json')['result']['pending'])
        data = self.invoke(*APPROVE, '--json', code=2)
        self.assertEqual(data['error']['message'], 'Permission request expired')
        self.assertIsNone(store.consume_permission_response('p'))

    def test_approved_request_is_not_offered_for_retry(self):
        store, thread = self.supervise('p1', 'p2+')
        deadline = time.monotonic() + 20
        while store.read_state().get('permission_request_id') != 'p2':
            self.assertLess(time.monotonic(), deadline)
            time.sleep(0.02)
        store.write_permission_response('p2', 'allow', attempt_id='a', reject_expired=True)
        thread.join(30)
        self.assertEqual(store.read_state()['status'], cli.rt.RETRY_WITH_APPROVAL)
        pending = self.invoke('inspect', 'w', '--json')['result']['pending']
        self.assertEqual(pending['request_id'], 'p1')

    def test_approval_stalled_past_the_deadline_loses(self):
        store = self.worker(cli.rt.WAITING_PERMISSION)
        store.write_permission_request('p', {})
        # The approver passed its checks, then stalled; the supervisor expired the request.
        self.assertTrue(store.expire_permission('p'))
        with self.assertRaisesRegex(ValueError, 'expired'):
            store.write_permission_response('p', 'allow', attempt_id='a', reject_expired=True)
        self.assertIsNone(store.consume_permission_response('p'))

    def test_published_approval_beats_expiry(self):
        store = self.worker(cli.rt.WAITING_PERMISSION)
        store.write_permission_request('p', {})
        store.write_permission_response('p', 'allow', attempt_id='a', reject_expired=True)
        self.assertFalse(store.expire_permission('p'))
        self.assertEqual(store.consume_permission_response('p')['decision'], 'allow')

    def test_unrecordable_expiry_still_denies(self):
        expire = self.mock(cli.rt.WorkerStore, 'expire_permission', side_effect=OSError('full'))
        store, thread = self.supervise('p1')
        thread.join(30)
        self.assertFalse(thread.is_alive())
        self.assertEqual(expire.call_count, 5)
        self.assertEqual(store.read_state()['status'], cli.rt.RETRY_WITH_APPROVAL)
        denial = [e for e in store.read_events() if e['type'] == 'PERMISSION_DENIED'][-1]
        self.assertEqual(denial['data']['reason'], 'permission_timeout')
        self.assertTrue((store.control_dir / 'a' / 'perm-p1.req.json').exists())

    def test_published_approval_wins_when_the_mailbox_cannot_be_written(self):
        self.mock(cli.rt.WorkerStore, 'expire_permission', side_effect=OSError('full'))
        self.mock(cli.rt.WorkerStore, 'consume_permission_response', side_effect=OSError('full'))
        store, thread = self.supervise('p1+')
        self.await_request(store, 'p1')
        store.write_permission_response('p1', 'allow', attempt_id='a', reject_expired=True)
        thread.join(30)
        self.assertFalse(thread.is_alive())
        self.assertEqual(store.read_state()['status'], cli.rt.COMPLETED)

    def live(self, **state):
        store = self.worker(cli.rt.WAITING_PERMISSION, **state)
        lock = cli.engine.acquire_lock(store.lock_path)
        self.addCleanup(lock.close)
        store.write_permission_request('p', {})
        return store, store.control_dir / 'a' / 'perm-p.req.json'

    def assert_nothing_pending(self):
        self.assertIsNone(self.invoke('inspect', 'w', '--json')['result']['pending'])
        data = self.invoke('wait', 'w', '--json', code=1)
        self.assertEqual((data['result']['pending'], data['error']['code']),
                         (None, 'approval_unavailable'))
        self.assertEqual(self.text('inspect', 'w')[0], 0)
        self.invoke(*APPROVE, '--json', code=2)

    def test_missing_or_garbled_request_is_not_pending(self):
        _, path = self.live(permission_request_id='p')
        for content in ('{"consu', '[]', None):
            with self.subTest(content=content):
                if content is None:
                    path.unlink()
                else:
                    path.write_text(content, encoding='utf-8')
                self.assert_nothing_pending()

    def test_request_lacking_fields_is_not_pending(self):
        _, path = self.live(permission_request_id='p')
        full = json.loads(path.read_text(encoding='utf-8'))
        broken = [{'consumed': False}, dict(full, data=None), dict(full, consumed='no')]
        broken += [{k: v for k, v in full.items() if k != key} for key in full
                   if key != 'raw_request_id']
        for record in broken:
            with self.subTest(record=record):
                path.write_text(json.dumps(record), encoding='utf-8')
                self.assert_nothing_pending()

    def test_invalid_or_mismatched_request_id_is_not_pending(self):
        store, path = self.live(permission_request_id='p')
        full = json.loads(path.read_text(encoding='utf-8'))
        store.write_permission_request('other', {})
        for state_id, record_id in (('p/1', 'p'), ('p', 'older'), ('p', 'p/1')):
            with self.subTest(state_id=state_id, record_id=record_id):
                store.write_state(dict(store.read_state(), permission_request_id=state_id))
                path.write_text(json.dumps(dict(full, req_id=record_id)), encoding='utf-8')
                self.assert_nothing_pending()

    def test_state_still_changing_returns_latest_without_request(self):
        store, _ = self.live(permission_request_id='p')
        read = cli.engine.pending_permission
        moves = []

        def move_on(store_, state):
            pending = read(store_, state)
            moves.append('n%d' % len(moves))
            store.write_permission_request(moves[-1], {})
            store.write_state(dict(state, permission_request_id=moves[-1]))
            return pending
        self.mock(cli.engine, 'pending_permission', side_effect=move_on)
        result = self.invoke('inspect', 'w', '--json')['result']
        self.assertEqual((result['status'], result['pending'], len(moves)),
                         (cli.rt.WAITING_PERMISSION, None, 3))
        self.assertNotIn('--request-id', self.text('inspect', 'w')[1])

    def test_unreadable_request_is_not_pending(self):
        self.live(permission_request_id='p')
        read = cli.rt._read_json

        def locked(path):
            if path.name.endswith('.req.json'):
                raise PermissionError('being replaced')
            return read(path)
        self.mock(cli.rt, '_read_json', side_effect=locked)
        self.assert_nothing_pending()

    def test_request_vanishing_after_it_was_read_is_not_pending(self):
        _, path = self.live(permission_request_id='p')
        read = cli.engine.pending_permission

        def vanish(store, state):
            pending = read(store, state)
            path.unlink(missing_ok=True)
            return pending
        self.mock(cli.engine, 'pending_permission', side_effect=vanish)
        self.assertIsNone(self.invoke('inspect', 'w', '--json')['result']['pending'])

    def test_request_vanishing_during_approval_is_rejected(self):
        self.mock(cli.engine, 'ADAPTERS', new={'fake': LiveAdapter})
        self.mock(cli.engine, 'config', return_value={'provider_name': 'fake', 'spec': {}})
        store, path = self.live(permission_request_id='p')
        read = cli.engine.request

        def vanish(*args):
            found = read(*args)
            path.unlink()
            return found
        self.mock(cli.engine, 'request', side_effect=vanish)
        data = self.invoke(*APPROVE, '--json', code=2)
        self.assertEqual(data['error']['message'], 'Permission request is no longer pending')
        self.assertFalse(path.with_name('perm-p.res.json').exists())

    def test_older_state_request_vanishing_while_listed(self):
        _, path = self.live()
        stat = Path.stat

        def vanished(target, *args, **kwargs):
            if target.name == path.name:
                raise FileNotFoundError(str(target))
            return stat(target, *args, **kwargs)
        with patch.object(Path, 'stat', vanished):
            self.assertIsNone(self.invoke('inspect', 'w', '--json')['result']['pending'])

    def test_unreadable_live_record_does_not_offer_an_older_request(self):
        store = self.pending({})
        store.append_event({'type': 'PERMISSION_REQUEST', 'ts': '2002',
                            'data': {'request_id': 'q'}})
        store.write_permission_request('q', {})
        (store.control_dir / 'a' / 'perm-q.req.json').write_text('{', encoding='utf-8')
        self.assertIsNone(self.invoke('inspect', 'w', '--json')['result']['pending'])

    def test_older_state_considers_only_the_newest_request(self):
        store = self.worker(cli.rt.WAITING_PERMISSION)
        lock = cli.engine.acquire_lock(store.lock_path)
        self.addCleanup(lock.close)
        for age, request_id in enumerate(('p1', 'p2')):
            store.write_permission_request(request_id, {})
            path = store.control_dir / 'a' / ('perm-' + request_id + '.req.json')
            if request_id == 'p2':
                store.write_permission_response('p2', 'allow', attempt_id='a')
                store.consume_permission_response('p2')
            os.utime(path, (1000 + age, 1000 + age))
        self.assertIsNone(self.invoke('inspect', 'w', '--json')['result']['pending'])

    def test_answered_request_does_not_fall_back_to_an_older_one(self):
        store = self.worker(cli.rt.WAITING_PERMISSION, permission_request_id='p2')
        lock = cli.engine.acquire_lock(store.lock_path)
        self.addCleanup(lock.close)
        store.write_permission_request('p1', {})
        store.write_permission_request('p2', {})
        store.write_permission_response('p2', 'allow', attempt_id='a')
        data = self.invoke('wait', 'w', '--json', code=1)
        self.assertIsNone(data['result']['pending'])
        self.assertEqual(data['error']['code'], 'approval_submitted')

    def test_earlier_attempt_requests_are_ignored(self):
        store = self.worker(cli.rt.WAITING_PERMISSION)
        store.write_permission_request('p1', {})
        store.write_state(dict(status=cli.rt.WAITING_PERMISSION, attempt_id='b',
                               permission_request_id='p2'))
        lock = cli.engine.acquire_lock(store.lock_path)
        self.addCleanup(lock.close)
        store.write_permission_request('p2', {})
        pending = self.invoke('inspect', 'w', '--json')['result']['pending']
        self.assertEqual((pending['attempt_id'], pending['request_id']), ('b', 'p2'))
        data = self.invoke('approve', 'w', '--attempt-id', 'a', '--request-id', 'p1',
                           '--decision', 'deny', '--json', code=2)
        self.assertEqual(data['error']['message'], 'No matching pending attempt')

    def test_json_option_cannot_be_abbreviated(self):
        store = self.worker(cli.rt.RETRY_WITH_APPROVAL)
        for argv in (['cancel', 'w', '--j'], ['cancel', 'w', '--jso'], ['inspect', 'w', '--js'],
                     ['wait', 'w', '--j'], ['reply', 'w', '--j'], APPROVE + ['--j'],
                     ASK + ['q', '--j']):
            with self.subTest(argv=argv):
                out, err = StringIO(), StringIO()
                with redirect_stdout(out), redirect_stderr(err):
                    with self.assertRaises(SystemExit) as caught:
                        cli.main(argv)
                self.assertEqual((caught.exception.code, out.getvalue()), (2, ''))
                self.assertIn('unrecognized arguments', err.getvalue())
        self.assertEqual(store.read_state()['status'], cli.rt.RETRY_WITH_APPROVAL)
        # Abbreviations of the other options still work.
        self.assertEqual(self.text('reply', 'w', '--ta', '5'), (0, '\n'))
        self.assertEqual(self.invoke('wait', 'w', '--time', '1', '--json', code=1)['command'],
                         'wait')

    def test_completed_wait_ignores_unreadable_statistics(self):
        self.worker(cli.rt.COMPLETED, usage={'input_tokens': 'many'}, updated_at='bad')
        self.assertEqual(self.text('wait', 'w'), (0, ''))
        result = self.invoke('wait', 'w', '--json')['result']
        self.assertEqual((result['context_tokens'], result['idle_sec']), (None, None))

    def test_text_usage_does_not_mention_json(self):
        out, err = StringIO(), StringIO()
        with redirect_stdout(out), redirect_stderr(err), self.assertRaises(SystemExit):
            cli.main(['inspect'])
        self.assertEqual(out.getvalue(), '')
        self.assertNotIn('--json', err.getvalue())

    def test_reusable_runner_handles_sys_exit(self):
        def handler():
            print('progress')
            sys.stderr.write('run: broken\n')
            sys.exit(2)
        out, err = StringIO(), StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            self.assertEqual(cli.run_json('run', handler), 2)
        self.assertEqual(json.loads(out.getvalue())['error'],
                         {'code': 'invalid_request', 'message': 'run: broken'})
        self.assertIn('progress', err.getvalue())

    def test_ascii_console(self):
        self.worker(cli.rt.COMPLETED, last_message='한글')
        proc = subprocess.run(
            [sys.executable, '-m', 'liteorche', 'reply', 'w', '--json'], capture_output=True,
            env=dict(os.environ, PYTHONPATH=str(SCRIPTS), PYTHONIOENCODING='ascii'), timeout=15)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(json.loads(proc.stdout)['result']['reply'], '한글')


class FinalReviewCliRegressionTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        env = patch.dict(os.environ, LITEORCHE_HOME=str(self.root))
        env.start()
        self.addCleanup(env.stop)

    def mock(self, module, name, **kwargs):
        target = patch.object(module, name, **kwargs)
        self.addCleanup(target.stop)
        return target.start()

    def dispatched(self, status, **state):
        def dispatch(run_id, spec, prompt, row, save):
            cli.rt.WorkerStore(None, 'r', 'w').write_state(
                dict(status=status, attempt_id='a', **state))
            row['worker_id'] = 'w'
            return 'w'
        return self.mock(cli.engine, 'dispatch', side_effect=dispatch)

    def test_text_ask_failures_match_baseline(self):
        for error, expected_code, message in (
                (TimeoutError('not ready'), 124, 'not ready'),
                (ValueError('bad start'), 2, 'bad start')):
            with self.subTest(message=message):
                target = patch.object(cli.engine, 'dispatch')
                dispatch = target.start()
                def fail(run_id, spec, prompt, row, save, error=error):
                    row['worker_id'] = 'w'
                    raise error
                dispatch.side_effect = fail
                try:
                    out, err = StringIO(), StringIO()
                    with redirect_stdout(out), redirect_stderr(err):
                        code = cli.main(ASK + ['q'])
                    self.assertEqual((code, out.getvalue(), err.getvalue()),
                                     (expected_code, '', 'ask: ' + message + '\n'))
                finally:
                    target.stop()

        self.dispatched(cli.rt.COMPLETED)
        self.mock(cli.engine, 'extract_reply', side_effect=ValueError('reply failed'))
        out, err = StringIO(), StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            code = cli.main(ASK + ['q'])
        self.assertEqual((code, out.getvalue(), err.getvalue()),
                         (2, '', 'ask: reply failed\n'))

    def test_text_ask_empty_run_id_is_invalid(self):
        out, err = StringIO(), StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            code = cli.main(['ask', '--run-id', '', '--provider', 'codex',
                             '--question', 'q'])
        self.assertEqual(code, 2)
        self.assertEqual(out.getvalue(), '')
        self.assertIn('ask: Invalid identifier', err.getvalue())

    def test_supervisor_saves_launch_env_values_unaltered(self):
        secret = 'super-secret-token'
        script = self.root / 'secret_worker.py'
        script.write_text(
            "import json, os\n"
            "print(json.dumps({'type': 'MESSAGE',\n"
            "                  'text': 'reply ' + os.environ['API_TOKEN']}), flush=True)\n"
            "print(json.dumps({'type': 'PERMISSION_REQUEST', 'request_id': 'p1',\n"
            "                  'tool_input': {'cmd': 'echo ' + os.environ['API_TOKEN']}}),\n"
            "      flush=True)\n",
            encoding='utf-8')
        store = cli.rt.WorkerStore(None, 'r', 'w')
        with patch.dict(os.environ, {'API_TOKEN': secret}):
            supervisor.run_supervisor(
                store, LiveAdapter(), [sys.executable, str(script)], 'task',
                str(self.root), 'a', profile_env=None,
                live_permission=False,
                poll_interval=0.02, permission_timeout=1)
        saved = store.events_path.read_text(encoding='utf-8')
        state = store.read_state()
        # Saved data drives decisions; secrets are hidden only where it is shown.
        self.assertNotIn('[REDACTED]', saved)
        self.assertEqual(state['last_message'], 'reply ' + secret)

if __name__ == '__main__':
    unittest.main()
