import argparse
from contextlib import redirect_stderr, redirect_stdout
import hashlib
import io
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import textwrap
import threading
import time
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'skills' / 'orche-lite' / 'scripts'))

from liteorche import cli, detach
from liteorche import orchestration as orch
from liteorche import runtime as rt
from liteorche import steer
from liteorche.platform_compat import acquire_lock, atomic_write_json
from liteorche.providers.base import Capabilities, Event, ProviderAdapter
from liteorche.supervisor import run_supervisor, wait_worker as supervisor_wait_worker

Namespace = argparse.Namespace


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
        if kind == 'permission':
            data = {k: v for k, v in payload.items() if k != 'kind'}
            return [Event('PERMISSION_REQUEST', data)]
        if kind == 'usage':
            data = {k: v for k, v in payload.items() if k != 'kind'}
            return [Event('USAGE', data)]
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


class OrchestrationTestBase(unittest.TestCase):
    def setUp(self):
        self.load_probes = cli.usage.load_and_run_usage_probes
        probes = patch.object(cli.usage, 'load_and_run_usage_probes', return_value=[])
        probes.start()
        self.addCleanup(probes.stop)
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.home = self.root / 'home'
        self.home.mkdir()
        env = patch.dict(os.environ, {'LITEORCHE_HOME': str(self.home)})
        env.start()
        self.addCleanup(env.stop)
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

    def _script(self, body, log=None):
        self._script_index += 1
        path = self.root / ('fake_cli_%d.py' % self._script_index)
        header = (
            "import json, os, re, sys, time\n"
            "LOG = %r\n"
            "args = sys.argv[1:]\n"
            "resume = args[args.index('--resume') + 1] if '--resume' in args else None\n"
            "live = '--live' in args\n"
            "if live:\n"
            "    raw = sys.stdin.readline()\n"
            "    try:\n"
            "        parsed = json.loads(raw)\n"
            "        prompt = parsed.get('text', raw) if isinstance(parsed, dict) else raw\n"
            "    except Exception:\n"
            "        prompt = raw\n"
            "else:\n"
            "    prompt = sys.stdin.read()\n"
            "m = re.search(r'\\[STEP_ID:\\s*([^\\]]+)\\]', prompt)\n"
            "tag = m.group(1).strip() if m else ''\n"
            "if LOG:\n"
            "    with open(LOG, 'a', encoding='utf-8') as _f:\n"
            "        _f.write(json.dumps({'args': args, 'resume': resume, 'prompt': prompt, "
            "'tag': tag}, ensure_ascii=False) + '\\n')\n"
            "def emit(obj):\n"
            "    sys.stdout.write(json.dumps(obj, ensure_ascii=False) + '\\n')\n"
            "    sys.stdout.flush()\n"
        ) % (str(log) if log else None)
        path.write_text(header + textwrap.dedent(body), encoding='utf-8')
        return path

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
        (repo / 'a.txt').write_text('base\n', encoding='utf-8')
        (repo / 'allowed.txt').write_text('base\n', encoding='utf-8')
        self._git(repo, 'add', 'a.txt', 'allowed.txt')
        self._git(repo, 'commit', '-q', '-m', 'init')
        return repo

    def _wait_status(self, store, expected, timeout=5.0):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            state = store.read_state()
            if state.get('status') == expected:
                return state
            time.sleep(0.02)
        self.fail('expected %s, got %r' % (expected, store.read_state()))

    def _wait_attempt_status(self, store, attempt_id, expected, timeout=5.0):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            state = store.read_state()
            if state.get('attempt_id') == attempt_id and state.get('status') == expected:
                return state
            time.sleep(0.02)
        self.fail('expected attempt %s status %s, got %r' % (
            attempt_id, expected, store.read_state()))

    def _dispatch(self, run_id, script, prompt='hi', cwd=None, **spec_extra):
        FakeAdapter.script = str(script)
        spec = dict(provider='fake', cwd=str(cwd or self.root), title='t',
                    step_id=spec_extra.pop('step_id', 's1'), mode=None, thinking=None,
                    **spec_extra)
        row = {}
        worker = orch.dispatch(run_id, spec, prompt, row, lambda: None)
        return worker, row

    def _launch(self, run_id, script, brief_text, cwd=None, step_id='w1'):
        FakeAdapter.script = str(script)
        brief = self.root / ('brief_%s.txt' % step_id)
        brief.write_text(brief_text, encoding='utf-8')
        args = Namespace(run_id=run_id, title='t', provider='fake', mode=None,
                         thinking=None, cwd=str(cwd or self.root), step_id=step_id,
                         brief_file=brief)
        out = io.StringIO()
        with redirect_stdout(out):
            cli.cmd_launch(args)
        return out.getvalue().strip()

    def _plan(self, steps, cwd, name='plan.json'):
        path = self.root / name
        path.write_text(json.dumps({'cwd': str(cwd), 'steps': steps}), encoding='utf-8')
        return path

    def _step(self, sid, **overrides):
        step = dict(step_id=sid, title='Task ' + sid, provider='fake',
                    brief='Implement ' + sid, allow=[], require_change=False)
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


class LowLevelWorkerTests(OrchestrationTestBase):
    @patch.object(rt, 'resolve_safe_executable', return_value=sys.executable)
    def test_worker_rule_preserves_prompt_and_is_idempotent(self, resolve):
        store = rt.WorkerStore(None, 'r', 'w')
        spec = dict(provider='pi/test-model', cwd=str(self.root))
        rule = orch.NO_NESTED_AGENTS + '\n'
        for text, separator in (('', ''), ('task  ', '\n\n'), ('task\n', '\n'),
                                ('task\n\n', ''), ('task\n\n\n', '')):
            with self.subTest(text=text):
                prompt = orch.prepare_launch(store, 'a', text, spec)['prompt']
                self.assertEqual(prompt, text + separator + rule)
                resumed = orch.prepare_launch(store, 'b', prompt, spec, session='s')
                self.assertEqual(resumed['prompt'], prompt)

    @patch.object(rt, 'resolve_safe_executable', return_value=sys.executable)
    def test_agy_argv_includes_worker_rule_once(self, resolve):
        store = rt.WorkerStore(None, 'r', 'w')
        spec = dict(provider='agy', cwd=str(self.root))
        data = orch.prepare_launch(store, 'a', 'task', spec)
        self.assertTrue(data['prompt'].endswith('task\n\n' + orch.NO_NESTED_AGENTS + '\n'))
        self.assertEqual(data['cmd'].count(data['prompt']), 1)
        self.assertEqual(data['prompt'].count(orch.NO_NESTED_AGENTS), 1)

    @patch.object(rt, 'resolve_safe_executable', return_value=sys.executable)
    def test_pi_and_gemini_routing(self, resolve):
        store = rt.WorkerStore(None, 'r', 'w')
        for provider, name, resume, flags in (
                ('pi', 'PiAdapter', '--session', ['--thinking', 'high']),
                ('gemini', 'GeminiAdapter', '--resume', ['--approval-mode', 'default'])):
            with self.subTest(provider=provider):
                spec = dict(provider=provider + '/test-model', cwd=str(self.root),
                            thinking='high', mode='default')
                data = orch.prepare_launch(store, 'a', 'task', spec, session='s1')
                self.assertEqual(data['adapter'], 'liteorche.providers.' + provider + ':' + name)
                self.assertFalse(data['live_permission'])
                self.assertEqual(data['cmd'][-4:], flags + [resume, 's1'])
                self.assertEqual(data['prompt'], 'task\n\n' + orch.NO_NESTED_AGENTS + '\n')
                self.assertNotIn('task', data['cmd'])
        with self.assertRaises(orch.ProfileError):
            orch.prepare_launch(store, 'a', 'task', dict(provider='gemini', cwd=str(self.root), mode='yolo'))

    @patch.object(rt, 'resolve_safe_executable', return_value=sys.executable)
    def test_pi_read_only_defaults_and_resume(self, resolve):
        store = rt.WorkerStore(None, 'r', 'w')
        for role in (dict(cmd='ask'), dict(kind='review')):
            spec = dict(provider='pi/test-model', cwd=str(self.root), **role)
            data = orch.prepare_launch(store, 'a', 'task', spec)
            self.assertEqual(data['spec']['mode'], 'read-only')
            resumed = orch.prepare_launch(store, 'b', 'more', data['spec'], session='s')
            for cmd in (data['cmd'], resumed['cmd']):
                self.assertEqual(cmd[cmd.index('--tools') + 1], 'read,grep,find,ls')
            explicit = orch.prepare_launch(store, 'c', 'task', dict(spec, mode='default'))
            self.assertIn('--tools', explicit['cmd'])
            self.assertTrue(explicit['spec']['read_only'])

    @patch.object(rt, 'resolve_safe_executable', return_value=sys.executable)
    def test_pi_read_only_overrides_profile_tools(self, resolve):
        store = rt.WorkerStore(None, 'r', 'w')
        spec = dict(provider='reviewer', kind='review', cwd=str(self.root))
        profile = dict(provider='pi', args=['--tools', 'bash,write'])
        with patch.object(orch, 'resolve_profile', return_value=profile):
            for session in (None, 's'):
                cmd = orch.prepare_launch(store, 'a', 'task', spec, session=session)['cmd']
                self.assertLess(cmd.index('bash,write'), cmd.index('--no-mcp'))
                self.assertEqual(cmd[cmd.index('--no-mcp'):][:3],
                                 ['--no-mcp', '--tools', 'read,grep,find,ls'])
            profile['args'].append('--')
            with self.assertRaises(orch.ProfileError):
                orch.prepare_launch(store, 'a', 'task', spec)

    @patch.object(rt, 'resolve_safe_executable', return_value=sys.executable)
    def test_gemini_stdin_prompt(self, resolve):
        store = rt.WorkerStore(None, 'r', 'w')
        spec = dict(provider='gemini/test-model', cwd=str(self.root))
        prompt = 'Check & echo %PATH%\n"second line"' * 5000
        for session in (None, 's1'):
            data = orch.prepare_launch(store, 'a', prompt, spec, session=session)
            self.assertEqual(data['prompt'], prompt + '\n\n' + orch.NO_NESTED_AGENTS + '\n')
            self.assertNotIn(prompt, data['cmd'])

    @patch.object(rt, 'resolve_safe_executable', return_value=sys.executable)
    def test_reuse_checks_identity_and_preserves_read_only(self, resolve):
        store = rt.WorkerStore(None, 'reuse', 'worker')
        spec = dict(provider='codex/model', cwd=str(self.root), cmd='ask',
                    title='Review task', step_title='Original task', phase='review')
        data = orch.prepare_launch(store, 'a', 'task', spec)
        atomic_write_json(store.worker_dir / 'launch-a.json', data)
        store.write_state(dict(status=rt.STARTING, attempt_id='a'))
        store.update_state(lambda state: dict(status=rt.COMPLETED, attempt_id='a', session_id='s'))
        self.assertTrue(store.read_state()['read_only'])
        with patch.object(orch, 'start') as start:
            for key, change in [('cwd', {'cwd': str(self.home)}),
                                ('provider', {'provider': 'pi/model'}),
                                ('model', {'provider': 'codex/other'}),
                                ('model', {'model': 'other'}),
                                ('read-only', {'mode': 'workspace-write'})]:
                with self.subTest(change=change), self.assertRaisesRegex(ValueError, key):
                    orch.dispatch('reuse', change, 'task', {}, lambda: None, reuse='worker')
            start.assert_not_called()
            orch.send('worker', 'follow up')
            resumed = start.call_args.args[1]
            self.assertTrue(resumed['spec']['read_only'])
            self.assertEqual(resumed['spec']['phase'], 'review')
            self.assertEqual(resumed['spec']['step_title'], 'Original task')
            self.assertIn('sandbox_mode=read-only', resumed['cmd'])
            orch.dispatch('reuse', dict(title='New task', kind='impl'), 'task', {},
                          lambda: None, reuse='worker')
            reused = start.call_args.args[1]['spec']
            self.assertEqual((reused['step_title'], reused['phase']), ('New task', 'impl'))
            store.write_state(dict(status=rt.RETRY_WITH_APPROVAL, attempt_id='a', session_id='s'))
            with self.assertRaisesRegex(ValueError, 'read-only'):
                orch.approve(store, 'a', 'a', 'allow', 'workspace-write')
            orch.approve(store, 'a', 'a', 'deny')
            retry = start.call_args.args[1]
            self.assertEqual(retry['retry_of'], 'a')
            self.assertTrue(retry['spec']['read_only'])
            self.assertIn('sandbox_mode=read-only', retry['cmd'])

    def test_launch_wait_inspect_reply_send_archive(self):
        log = self.root / 'invocations.jsonl'
        script = self._script('''
            emit({'kind': 'session', 'session_id': 'sess-1'})
            if tag == 'w1':
                text = 'ID: w1\\nStatus: done\\nVerification: pass\\nNotes: none'
            else:
                text = 'echo:' + prompt.strip()
            emit({'kind': 'message', 'text': text})
            emit({'kind': 'completed'})
        ''', log=log)
        worker = self._launch('r1', script, '[STEP_ID: w1]\\nhello')
        store = orch.lookup(worker)
        state = supervisor_wait_worker(store, timeout=5, poll_interval=0.02)
        self.assertEqual(state['status'], rt.COMPLETED)
        self.assertEqual(state['session_id'], 'sess-1')
        self.launcher.wait_idle()

        code, out, _ = self._capture(cli.cmd_inspect, Namespace(agent_id=worker))
        self.assertIsNone(code)
        self.assertIn('status: COMPLETED', out)
        self.assertIn('ctx: unknown', out)

        code, out, err = self._capture(
            orch.cmd_reply, Namespace(agent_id=worker, tail=20, expect='w1', kind='impl'))
        self.assertIsNone(code)
        self.assertIn('ID: w1', out)
        code, out, err = self._capture(
            orch.cmd_reply, Namespace(agent_id=worker, tail=20, expect='other', kind='impl'))
        self.assertEqual(code, 2)
        self.assertIn('reply validation failed', err)

        old_attempt = state['attempt_id']
        brief2 = self.root / 'brief2.txt'
        brief2.write_text('second', encoding='utf-8')
        cli.cmd_send(Namespace(agent_id=worker, brief_file=brief2))
        state2 = supervisor_wait_worker(store, timeout=5, poll_interval=0.02)
        self.assertEqual(state2['status'], rt.COMPLETED)
        self.assertNotEqual(state2['attempt_id'], old_attempt)
        self.assertEqual(state2['last_message'], 'echo:second\n\n' + orch.NO_NESTED_AGENTS)
        launch_cfg = orch.config(store, state2['attempt_id'])
        self.assertIn('--resume', launch_cfg['cmd'])
        self.assertIn('sess-1', launch_cfg['cmd'])
        self.launcher.wait_idle()

        code, out, _ = self._capture(
            cli.cmd_archive, Namespace(run_id='r1', agent_id=worker))
        self.assertIsNone(code)
        self.assertIn('ARCHIVED:', out)
        code, out, _ = self._capture(
            cli.cmd_archive, Namespace(run_id='r1', agent_id=worker))
        self.assertIn('ARCHIVED: already', out)

    def test_wait_timeout_cancel_archive_skip_and_cleanup(self):
        slow = self._script('''
            emit({'kind': 'session', 'session_id': 'sess-slow'})
            time.sleep(30)
        ''')
        fast = self._script('''
            emit({'kind': 'session', 'session_id': 'sess-fast'})
            emit({'kind': 'message', 'text': 'done'})
            emit({'kind': 'completed'})
        ''')
        fast_worker, _ = self._dispatch('r2', fast, prompt='fast')
        fast_store = orch.lookup(fast_worker)
        self.assertEqual(
            supervisor_wait_worker(fast_store, timeout=5, poll_interval=0.02)['status'],
            rt.COMPLETED)
        slow_worker, _ = self._dispatch('r2', slow, prompt='slow')
        slow_store = orch.lookup(slow_worker)
        self._wait_status(slow_store, rt.RUNNING)

        code, out, _ = self._capture(
            cli.cmd_wait, Namespace(agent_id=slow_worker, timeout=0.1))
        self.assertEqual(code, 124)
        self.assertIn('status: RUNNING', out)

        code, out, _ = self._capture(
            cli.cmd_archive, Namespace(run_id='r2', agent_id=slow_worker))
        self.assertIsNone(code)
        self.assertIn('SKIPPED_NON_IDLE', out)

        code, out, _ = self._capture(cli.cmd_cleanup, Namespace(run_id='r2'))
        self.assertIsNone(code)
        self.assertIn('ARCHIVED: 1', out)
        self.assertIn('SKIPPED_NON_IDLE:', out)
        self.assertTrue(orch.archived(fast_store))
        self.assertFalse(orch.archived(slow_store))

        code, out, _ = self._capture(
            cli.cmd_cancel, Namespace(agent_id=slow_worker))
        self.assertIsNone(code)
        self.assertIn('CANCELLED', out)
        self.assertEqual(slow_store.read_state()['status'], rt.CANCELLED)
        self.launcher.wait_idle()

    def test_cancel_retry_with_approval_worker(self):
        script = self._script('''
            emit({'kind': 'session', 'session_id': 'sess-cancel'})
            emit({'kind': 'permission', 'req_id': 'p1', 'tool_name': 'bash',
                  'tool_input': {'cmd': 'ls'}})
            sys.stdin.readline()
        ''')
        worker, _ = self._dispatch('r3', script)
        store = orch.lookup(worker)
        self._wait_status(store, rt.RETRY_WITH_APPROVAL)
        self.launcher.wait_idle()
        launches_before = sorted(store.worker_dir.glob('launch-*.json'))
        code, out, _ = self._capture(cli.cmd_cancel, Namespace(agent_id=worker))
        self.assertIsNone(code)
        self.assertIn('CANCELLED', out)
        self.assertEqual(store.read_state()['status'], rt.CANCELLED)
        self.assertEqual(sorted(store.worker_dir.glob('launch-*.json')), launches_before)

    def test_index_change_with_identical_working_file(self):
        repo = self._git_repo()
        path = repo / 'a.txt'
        path.write_text('first')
        self._git(repo, 'add', 'a.txt')
        path.write_text('working')
        snap = orch.snapshot(cwd=repo)
        self.assertEqual(orch.check_files(snap, [], True, False, cwd=repo)[0], [])
        path.write_text('second')
        self._git(repo, 'add', 'a.txt')
        path.write_text('working')
        self.assertEqual(orch.check_files(snap, [], True, False, cwd=repo)[:2], (['a.txt'], 3))
        self.assertEqual(orch.check_files(snap, ['a.txt'], True, True, cwd=repo)[:2], (['a.txt'], 0))

    def test_snapshot_and_check_files_codes(self):
        repo = self._git_repo()
        snap = orch.snapshot(cwd=repo)
        self.assertTrue(snap['git'])
        self.assertEqual(snap['files'], {})

        (repo / 'allowed.txt').write_text('changed\n', encoding='utf-8')
        changed, rc, error = orch.check_files(snap, ['allowed.txt'], True, True, cwd=repo)
        self.assertEqual((changed, rc, error), (['allowed.txt'], 0, ''))

        (repo / 'extra.txt').write_text('oops\n', encoding='utf-8')
        changed, rc, error = orch.check_files(snap, ['allowed.txt'], True, True, cwd=repo)
        self.assertEqual(rc, 3)
        self.assertIn('extra.txt', error)
        self.assertIn('extra.txt', changed)

        snap_clean = orch.snapshot(cwd=repo)
        changed, rc, error = orch.check_files(snap_clean, ['allowed.txt'], True, True, cwd=repo)
        self.assertEqual((changed, rc, error), ([], 4, 'NO_ALLOWED_CHANGE'))

        (repo / 'allowed.txt').write_text('committed\n', encoding='utf-8')
        self._git(repo, 'add', 'allowed.txt')
        self._git(repo, 'commit', '-q', '-m', 'later')
        changed, rc, error = orch.check_files(snap_clean, ['allowed.txt'], True, True, cwd=repo)
        self.assertEqual((changed, rc, error), ([], 5, 'UNEXPECTED_COMMIT'))
        # no_commit=False accepts the committed allowed change.
        changed, rc, error = orch.check_files(snap_clean, ['allowed.txt'], False, True, cwd=repo)
        self.assertEqual(rc, 0)
        self.assertEqual(changed, ['allowed.txt'])

        snap_file = self.root / 'snap.json'
        code, out, err = self._capture(
            orch.cmd_snapshot, Namespace(snap_file=str(snap_file)), cwd=repo)
        self.assertIsNone(code)
        self.assertTrue(snap_file.exists())
        code, out, err = self._capture(
            orch.cmd_check_files,
            Namespace(snapshot=str(snap_file), allow=['allowed.txt'],
                      no_commit=True, require_change=False), cwd=repo)
        self.assertIsNone(code)
        self.assertIn('CHANGED:', out)

    def test_snapshot_non_git_and_lock(self):
        non_git = self.root / 'plain'
        non_git.mkdir()
        self.assertEqual(orch.snapshot(cwd=non_git), {'git': False})
        snap_file = self.root / 'plain_snap.json'
        orch.cmd_snapshot(Namespace(snap_file=str(snap_file)), cwd=non_git)
        code, out, err = self._capture(
            orch.cmd_check_files,
            Namespace(snapshot=str(snap_file), allow=[], no_commit=True,
                      require_change=False), cwd=non_git)
        self.assertIsNone(code)
        self.assertIn('CHANGED: skipped (non-git)', out)

        code, out, err = self._capture(
            orch.cmd_lock, Namespace(key='lock-test', command=[]))
        self.assertEqual(code, 2)
        self.assertIn('lock requires a command', err)
        code, out, err = self._capture(
            orch.cmd_lock,
            Namespace(key='lock-test', command=[sys.executable, '-c', 'raise SystemExit(7)']))
        self.assertEqual(code, 7)
        key = 'key-' + self.root.name
        lock_path = Path(tempfile.gettempdir()) / ('orche-lock-%s.lock' % orch.safe_key(key))
        with orch.file_lock(key):
            with self.assertRaises(BlockingIOError):
                acquire_lock(lock_path)

    def test_peek(self):
        text = self.root / 'lines.txt'
        text.write_text('a\nb\nc\n', encoding='utf-8')
        code, out, err = self._capture(
            cli.cmd_peek, Namespace(file=str(text), start=2, lines=2))
        self.assertIsNone(code)
        self.assertEqual(out, '2: b\n3: c\n')

        code, out, err = self._capture(
            cli.cmd_peek, Namespace(file=str(text), start=0, lines=2))
        self.assertEqual(code, 2)
        code, out, err = self._capture(
            cli.cmd_peek, Namespace(file=str(self.root / 'missing.txt'), start=1, lines=2))
        self.assertEqual(code, 2)
        binary = self.root / 'bin.dat'
        binary.write_bytes(b'abc\x00def')
        code, out, err = self._capture(
            cli.cmd_peek, Namespace(file=str(binary), start=1, lines=2))
        self.assertEqual(code, 2)
        self.assertIn('binary', err)
        bad_utf8 = self.root / 'bad.txt'
        bad_utf8.write_bytes(b'\xff\xfe')
        code, out, err = self._capture(
            cli.cmd_peek, Namespace(file=str(bad_utf8), start=1, lines=2))
        self.assertEqual(code, 2)
        many = self.root / 'many.txt'
        many.write_text(''.join('line %d\n' % i for i in range(250)), encoding='utf-8')
        code, out, err = self._capture(
            cli.cmd_peek, Namespace(file=str(many), start=1, lines=500))
        self.assertIsNone(code)
        self.assertIn('[peek truncated]', out)

    def test_ask_command(self):
        log = self.root / 'ask.jsonl'
        script = self._script('''
            emit({'kind': 'session', 'session_id': 'sess-ask'})
            emit({'kind': 'message', 'text': 'answer: ' + prompt.splitlines()[1]})
            emit({'kind': 'completed'})
        ''', log=log)
        FakeAdapter.script = str(script)
        orch.ADAPTERS['claude'] = FakeAdapter
        args = Namespace(run_id='rask', provider='claude', thinking=None,
                         cwd=str(self.root), timeout=5, question='what is this?',
                         agent_id=None)
        code, out, err = self._capture(cli.cmd_ask, args)
        self.assertIsNone(code)
        self.assertIn('answer:', out)
        self.assertIn('Question: what is this?', out)
        self.launcher.wait_idle()
        prompt = json.loads(log.read_text(encoding='utf-8'))['prompt']
        self.assertEqual(prompt.splitlines()[1], 'Question: what is this?')
        self.assertEqual(prompt.count(orch.NO_NESTED_AGENTS), 1)
        with self.assertRaises(ValueError):
            cli.cmd_ask(Namespace(run_id='rask2', provider='fake', thinking=None,
                                  cwd=str(self.root), timeout=5, question='   ',
                                  agent_id=None))


class PermissionApprovalTests(OrchestrationTestBase):
    def test_live_permission_allow_and_deny_roundtrip(self):
        FakeAdapter.live = True
        script = self._script('''
            emit({'kind': 'session', 'session_id': 'sess-live'})
            emit({'kind': 'permission', 'req_id': 'p1', 'tool_name': 'bash',
                  'tool_input': {'cmd': 'ls'}})
            response = sys.stdin.readline().strip()
            emit({'kind': 'message', 'text': 'response:' + response})
            if response.startswith('ALLOW'):
                emit({'kind': 'completed'})
            else:
                emit({'kind': 'completed', 'is_error': True})
        ''')
        for decision, expected_status in (('allow', rt.COMPLETED), ('deny', rt.FAILED)):
            with self.subTest(decision=decision):
                worker, _ = self._dispatch('rlive', script)
                store = orch.lookup(worker)
                state = self._wait_status(store, rt.WAITING_PERMISSION)
                req, data = orch.request(store, state)
                self.assertEqual(req, 'p1')
                self.assertEqual(data['tool_name'], 'bash')
                summary = orch.permission_summary(store, state)
                self.assertIn('WAITING_INPUT ' + worker + ' live_permission', summary)
                self.assertIn('--attempt-id ' + state['attempt_id'], summary)
                with self.assertRaises(ValueError):
                    orch.approve(store, 'wrong-attempt', 'p1', decision)
                with self.assertRaises(ValueError):
                    orch.approve(store, state['attempt_id'], 'wrong-req', decision)
                orch.approve(store, state['attempt_id'], 'p1', decision)
                final = supervisor_wait_worker(store, timeout=5, poll_interval=0.02)
                self.assertEqual(final['status'], expected_status)
                messages = [e['data'].get('text') for e in store.read_events()
                            if e['type'] == 'MESSAGE']
                self.assertIn('response:' + decision.upper() + ' p1', messages)
                self.launcher.wait_idle()

    def test_run_detects_waiting_input_stops_and_resumes_after_approval(self):
        FakeAdapter.live = True
        repo = self._git_repo('repo_waiting_input')
        script = self._script('''
            emit({'kind': 'session', 'session_id': 'sess-runlive'})
            emit({'kind': 'permission', 'req_id': 'p1', 'tool_name': 'bash',
                  'tool_input': {'cmd': 'ls'}})
            response = sys.stdin.readline().strip()
            if response.startswith('ALLOW'):
                with open('a.txt', 'w', encoding='utf-8') as f:
                    f.write('allowed')
                emit({'kind': 'message',
                      'text': 'ID: s1\\nStatus: done\\nVerification: pass'})
                emit({'kind': 'completed'})
            else:
                emit({'kind': 'completed', 'is_error': True})
        ''')
        FakeAdapter.script = str(script)
        plan = self._plan([
            self._step('s1', allow=['a.txt'], require_change=True),
        ], repo, 'waiting_input_plan.json')
        state_path = self.root / 'waiting_input_state.json'
        run = orch.Run(plan, state_path, run_id='rwait')
        code, out, err = self._capture(run.execute, out=self._out)
        self.assertEqual(code, 1, out + err)
        self.assertIn('NEEDS_INPUT', out)
        self.assertIn('WAITING_INPUT', out)
        self.assertIn('live_permission', out)
        state = json.loads(state_path.read_text(encoding='utf-8'))
        self.assertEqual(state['stop_reason'], 'needs_input')
        self.assertFalse(state['finished'])
        row = state['steps']['s1']
        self.assertEqual(row['status'], 'NEEDS_INPUT')
        store = orch.lookup(row['agent_id'], 'rwait')
        pending = store.read_state()
        self.assertEqual(pending['status'], rt.WAITING_PERMISSION)
        req, _ = orch.request(store, pending)
        orch.approve(store, pending['attempt_id'], req, 'allow')
        self.launcher.wait_idle()

        code, out, err = self._capture(run.execute, out=self._out)
        self.assertEqual(code, 0, out + err)
        self.assertIn('ALL_DONE', out)
        state2 = json.loads(state_path.read_text(encoding='utf-8'))
        self.assertEqual(state2['stop_reason'], 'completed')
        self.assertTrue(state2['finished'])
        self.assertEqual(state2['steps']['s1']['status'], 'DONE')
        self.assertEqual(len(list((self.home / 'runs' / 'rwait' / 'workers').iterdir())), 1)
        self.launcher.wait_idle()

    def test_retry_with_approval_resume_once(self):
        log = self.root / 'retry_log.jsonl'
        script = self._script('''
            emit({'kind': 'session', 'session_id': 'sess-retry'})
            if resume:
                emit({'kind': 'message',
                      'text': 'ID: s1\\nStatus: done\\nVerification: pass'})
                emit({'kind': 'completed'})
            else:
                emit({'kind': 'permission', 'req_id': 'p1', 'tool_name': 'bash',
                      'tool_input': {'cmd': 'ls'}})
                sys.stdin.readline()
        ''', log=log)
        worker, _ = self._dispatch('rretry', script, step_id='s1')
        store = orch.lookup(worker)
        state = self._wait_status(store, rt.RETRY_WITH_APPROVAL)
        self.launcher.wait_idle()
        old_attempt = state['attempt_id']
        req, data = orch.request(store, state)
        self.assertEqual(req, 'p1')
        self.assertIn('retry_with_approval', orch.permission_summary(store, state))

        orch.approve(store, old_attempt, 'p1', 'allow')
        final = supervisor_wait_worker(store, timeout=5, poll_interval=0.02)
        self.assertEqual(final['status'], rt.COMPLETED)
        self.assertNotEqual(final['attempt_id'], old_attempt)
        self.assertEqual(final['session_id'], 'sess-retry')
        cfg = orch.config(store, final['attempt_id'])
        self.assertEqual(cfg['retry_of'], old_attempt)
        self.assertIn('--resume', cfg['cmd'])
        self.assertIn('sess-retry', cfg['cmd'])
        self.assertIn('decision for this request only: allow', cfg['prompt'])
        self.assertEqual(cfg['prompt'].count(orch.NO_NESTED_AGENTS), 1)
        receipt = store.control_dir / ('retry-' + old_attempt)
        self.assertTrue(receipt.exists())
        self.assertEqual(receipt.read_text(encoding='utf-8'), final['attempt_id'])
        launches = list(store.worker_dir.glob('launch-*.json'))
        self.assertEqual(len(launches), 2)
        records = [json.loads(line) for line in log.read_text(encoding='utf-8').splitlines()]
        self.assertEqual([r['resume'] for r in records], [None, 'sess-retry'])
        self.launcher.wait_idle()

    def test_retry_timeout_does_not_reuse_old_approval(self):
        FakeAdapter.live = True
        self.launcher.permission_timeout = 0.8
        log = self.root / 'timeout_log.jsonl'
        script = self._script('''
            emit({'kind': 'session', 'session_id': 'sess-old'})
            if resume:
                emit({'kind': 'permission', 'req_id': 'p1', 'tool_name': 'bash',
                      'tool_input': {'cmd': 'new'}})
            else:
                emit({'kind': 'permission', 'req_id': 'p1', 'tool_name': 'bash',
                      'tool_input': {'cmd': 'old'}})
            response = sys.stdin.readline().strip()
            emit({'kind': 'message', 'text': 'got:' + response})
            sys.exit(1)
        ''', log=log)
        worker, _ = self._dispatch('rtimeout', script, step_id='s1')
        store = orch.lookup(worker)
        first = self._wait_status(store, rt.RETRY_WITH_APPROVAL, timeout=5)
        self.launcher.wait_idle()
        old_attempt = first['attempt_id']
        denials = [e for e in store.read_events() if e['type'] == 'PERMISSION_DENIED']
        self.assertEqual(denials[-1]['data']['reason'], 'permission_timeout')

        # An approval written for the old attempt must never satisfy a new attempt.
        store.write_permission_response('p1', 'allow', attempt_id=old_attempt)
        out = io.StringIO()
        with redirect_stdout(out):
            orch.approve(store, old_attempt, 'p1', 'allow', out=self._out)
        waiting = self._wait_status(store, rt.WAITING_PERMISSION, timeout=5)
        new_attempt = waiting['attempt_id']
        self.assertNotEqual(new_attempt, old_attempt)
        self.assertFalse((store.control_dir / new_attempt / 'perm-p1.res.json').exists())
        self.assertIn('WAITING_INPUT ' + worker + ' live_permission', out.getvalue())
        self.assertTrue((store.control_dir / old_attempt / 'perm-p1.res.json').exists())

        # After another timeout the coordinator must not auto-launch a third attempt.
        final = self._wait_attempt_status(store, new_attempt, rt.RETRY_WITH_APPROVAL, timeout=5)
        self.assertEqual(final['attempt_id'], new_attempt)
        self.assertEqual(len(list(store.worker_dir.glob('launch-*.json'))), 2)
        records = [json.loads(line) for line in log.read_text(encoding='utf-8').splitlines()]
        self.assertEqual(len(records), 2)
        self.assertEqual(records[1]['resume'], 'sess-old')
        self.launcher.wait_idle()

    def test_retry_receipt_blocks_replay_after_restart(self):
        FakeAdapter.live = False
        store = rt.WorkerStore(None, 'rrestart', 'wrestart')
        store.write_state(dict(status=rt.RETRY_WITH_APPROVAL, attempt_id='a1',
                               session_id='sess-1', started_at='2000-01-01T00:00:00+00:00',
                               approval_scope='command'))
        store.append_event({'type': 'PERMISSION_DENIED',
                            'data': {'req_id': 'p1', 'request': {}},
                            'ts': '2000-01-01T00:00:01+00:00'})
        spec = dict(provider='fake', cwd=str(self.root), mode=None, thinking=None,
                    title='t', step_id='s1')
        atomic_write_json(store.worker_dir / 'launch-a1.json', {
            'run_id': 'rrestart', 'worker_id': 'wrestart', 'attempt_id': 'a1',
            'provider_name': 'fake', 'spec': spec, 'cmd': [], 'prompt': 'p',
            'cwd': str(self.root), 'retry_of': None,
        })
        (store.control_dir / 'retry-a1').write_text('a2', encoding='utf-8')
        with self.assertRaises(FileExistsError):
            orch.approve(store, 'a1', 'p1', 'allow')
        self.assertFalse((store.worker_dir / 'launch-a2.json').exists())

    def test_allow_retry_wait_releases_dispatch_lock_and_timeout_succeeds(self):
        store = rt.WorkerStore(None, 'rtimeout', 'wtimeout')
        store.write_state(dict(status=rt.RETRY_WITH_APPROVAL, attempt_id='a1', session_id='s'))
        atomic_write_json(store.worker_dir / 'launch-a1.json', {
            'provider_name': 'fake', 'spec': {'provider': 'fake', 'cwd': str(self.root)}})

        def wait(worker, timeout):
            with acquire_lock(worker.worker_dir / 'dispatch.lock'):
                raise TimeoutError('still running')

        with patch.object(orch, 'start'), patch.object(orch, 'wait_worker', side_effect=wait):
            code, out, err = self._capture(cli.main, ['approve', 'wtimeout', '--attempt-id', 'a1',
                                                     '--request-id', 'a1', '--decision', 'allow'])
        self.assertEqual(code, 0, err)
        self.assertIn('RUNNING: wtimeout', out)

    def test_retry_without_session_rejected(self):
        store = rt.WorkerStore(None, 'rnosession', 'wnosession')
        store.write_state(dict(status=rt.RETRY_WITH_APPROVAL, attempt_id='a1',
                               session_id=None, started_at='2000-01-01T00:00:00+00:00'))
        store.append_event({'type': 'PERMISSION_DENIED',
                            'data': {'req_id': 'p1', 'request': {}},
                            'ts': '2000-01-01T00:00:01+00:00'})
        atomic_write_json(store.worker_dir / 'launch-a1.json', {
            'run_id': 'rnosession', 'worker_id': 'wnosession', 'attempt_id': 'a1',
            'provider_name': 'fake', 'spec': {'provider': 'fake', 'cwd': str(self.root)},
            'cmd': [], 'prompt': 'p', 'cwd': str(self.root), 'retry_of': None,
        })
        with self.assertRaises(ValueError):
            orch.approve(store, 'a1', 'p1', 'allow')


class RunAndBatchTests(OrchestrationTestBase):
    def test_usage_blocks_before_any_ask_debate_or_batch_launch(self):
        spec = self.root / 'spec.json'
        steps = [dict(step_id=p, title=p, kind='review', provider=p, brief_file='unused')
                 for p in ('codex', 'claude')]
        args = Namespace(spec=spec, state=self.root / 'batch.json', run_id='batch')
        for maximum, entries in ((None, [dict(provider='claude', status='ok', remaining_percent=5)]),
                                 (75, [dict(provider='codex', status='ok', remaining_percent=90)])):
            doc = dict(batch_index=1, steps=steps)
            if maximum:
                doc['max_usage'] = maximum
            spec.write_text(json.dumps(doc))
            with self.subTest(maximum=maximum), patch.object(orch, 'dispatch') as launch, \
                    patch.object(orch.usage, 'load_and_run_usage_probes', return_value=entries) as probes:
                with self.assertRaisesRegex(cli.api.LiteOrcheError, 'claude quota'):
                    cli.api.ask('question', 'claude', max_usage=maximum)
                with self.assertRaisesRegex(cli.api.LiteOrcheError, 'claude quota'):
                    cli.api.debate('question', ['codex', 'claude'], max_usage=maximum)
                with self.assertRaisesRegex(ValueError, 'claude quota'):
                    orch.Batch(args).dispatch()
                self.assertEqual(probes.call_count, 3)
                launch.assert_not_called()


    def _steer_phase_run(self, hold_tag, phase, message):
        repo = self._git_repo()
        self.flow_log = self.root / 'steer-flow.jsonl'
        orch.ADAPTERS['claude'] = FakeAdapter
        FakeAdapter.script = str(self._script('''
            from pathlib import Path
            root = Path(__file__).parent
            emit({'kind': 'session', 'session_id': resume or 'sess-' + tag})
            if not resume:
                (root / (tag + '.started')).write_text('started')
                if tag == %r:
                    time.sleep(15)
            if tag == 's1':
                Path('a.txt').write_text(tag)
                reply = 'Status: done\\nVerification: pass'
            elif '-rev' in tag:
                status = 'pass' if tag == 's1-rev2' else 'needs-fix'
                reply = 'Status: ' + status + '\\nFindings: ' + ('none' if status == 'pass' else 'fix it')
            else:
                reply = 'Status: done\\nVerification: pass'
            emit({'kind': 'message', 'text': 'ID: ' + tag + '\\n' + reply})
            emit({'kind': 'completed'})
        ''' % hold_tag, log=self.flow_log))
        step = self._step('s1', allow=['a.txt'], verify_cmd=['verify'],
                          review=True, review_provider='claude')
        plan = self._plan([step], repo)
        state = self.root / 'state.json'
        key = 'run-' + hashlib.sha256(str(state.resolve()).encode()).hexdigest()
        result = {}

        def target():
            with patch.object(orch, 'run_verify', return_value=(0, '')), orch.file_lock(key):
                run = orch.Run(plan, state, 'rsteer')
                result['run'] = run
                result['code'], result['out'], result['err'] = self._capture(
                    run.execute, out=self._out)

        thread = threading.Thread(target=target)
        thread.start()
        started = False
        try:
            marker = self.root / (hold_tag + '.started')
            deadline = time.monotonic() + 10
            while time.monotonic() < deadline:
                if marker.exists():
                    saved = json.loads(state.read_text(encoding='utf-8'))
                    row = saved['steps']['s1']
                    worker = row.get(phase + '_worker_id')
                    if worker and rt.WorkerStore(None, saved['run_id'], worker).read_state().get('session_id'):
                        started = True
                        break
                time.sleep(.02)
            if started:
                result['steer'] = steer.request_steer(state, message, 's1')
        finally:
            thread.join(timeout=15)
            self.assertFalse(thread.is_alive(), 'run did not finish')
            self.launcher.wait_idle()
        if not started:
            self.fail('worker did not start: %r' % (result,))
        return result

    @staticmethod
    def _flow_entries(path):
        return [json.loads(line) for line in path.read_text(encoding='utf-8').splitlines()]

    def test_steer_review_worker_adds_criteria_and_next_fix(self):
        result = self._steer_phase_run('s1-rev1', 'review', 'CHECK SECURITY')
        self.assertEqual(result['code'], 0, result.get('out', '') + result.get('err', ''))
        self.assertEqual(result['steer']['delivery'], 'delivered')
        row = result['run'].state['steps']['s1']
        self.assertEqual(row['steers'], ['CHECK SECURITY'])
        entries = self._flow_entries(self.flow_log)
        reviews = [entry for entry in entries if entry['tag'] == 's1-rev1']
        self.assertEqual(len(reviews), 2)
        self.assertEqual(reviews[1]['resume'], 'sess-s1-rev1')
        self.assertIn('CHECK SECURITY', reviews[1]['prompt'])
        self.assertIn('Added review criteria', reviews[1]['prompt'])
        fixes = [entry for entry in entries if entry['tag'] == 's1-fix1']
        self.assertEqual(len(fixes), 1)
        self.assertIn('CHECK SECURITY', fixes[0]['prompt'])
        rereviews = [entry for entry in entries if entry['tag'] == 's1-rev2']
        self.assertEqual(len(rereviews), 1)
        self.assertIn('CHECK SECURITY', rereviews[0]['prompt'])

    def test_steer_fix_worker_resumes_same_session(self):
        result = self._steer_phase_run('s1-fix1', 'fix', 'ALSO UPDATE DOCS')
        self.assertEqual(result['code'], 0, result.get('out', '') + result.get('err', ''))
        self.assertEqual(result['steer']['delivery'], 'delivered')
        row = result['run'].state['steps']['s1']
        self.assertEqual(row['steers'], ['ALSO UPDATE DOCS'])
        fixes = [entry for entry in self._flow_entries(self.flow_log)
                 if entry['tag'] == 's1-fix1']
        self.assertEqual(len(fixes), 2)
        first_session = fixes[0]['resume'] or 'sess-s1-fix1'
        self.assertEqual(fixes[1]['resume'], first_session)
        self.assertIn('ALSO UPDATE DOCS', fixes[1]['prompt'])
        self.assertEqual(fixes[1]['prompt'].count(orch.NO_NESTED_AGENTS), 1)

    def _nonresume_adapter(self):
        class NoResumeAdapter(FakeAdapter):
            @property
            def capabilities(self):
                return Capabilities(supports_resume=False, supports_steer=False)
        orch.ADAPTERS['fake'] = NoResumeAdapter
        self.addCleanup(lambda: orch.ADAPTERS.__setitem__('fake', FakeAdapter))
        return NoResumeAdapter

    def _run_nonresume_steer(self, adapter, body, replace=False, wait=5):
        repo = self._git_repo('repo_nore_' + ('replace' if replace else 'follow'))
        flow = self.root / ('nore_%s.jsonl' % ('replace' if replace else 'follow'))
        adapter.script = str(self._script(body, log=flow))
        step = self._step('s1', allow=['a.txt'], verify_cmd=['verify'])
        plan = self._plan([step], repo)
        state = self.root / ('nore_%s_state.json' % ('replace' if replace else 'follow'))
        result = {}

        def target():
            key = 'run-' + hashlib.sha256(str(state.resolve()).encode()).hexdigest()
            with patch.object(orch, 'run_verify', return_value=(0, '')), orch.file_lock(key):
                run = orch.Run(plan, state, 'rnore')
                result['run'] = run
                result['code'], result['out'], result['err'] = self._capture(
                    run.execute, out=self._out)

        thread = threading.Thread(target=target)
        thread.start()
        try:
            deadline = time.monotonic() + 10
            while time.monotonic() < deadline:
                if (self.root / 'nore-started').exists():
                    saved = json.loads(state.read_text(encoding='utf-8'))
                    row = saved['steps']['s1']
                    worker = row.get('impl_worker_id')
                    if worker and rt.WorkerStore(None, saved['run_id'], worker).read_state().get('session_id'):
                        break
                time.sleep(.02)
            else:
                self.fail('worker did not start')
            result['steer'] = steer.request_steer(
                state, 'NEW DIRECTION', 's1', replace=replace, wait=wait)
        finally:
            (self.root / 'nore-go').write_text('1')
            thread.join(timeout=15)
            self.assertFalse(thread.is_alive(), 'run did not finish')
            self.launcher.wait_idle()
        self.assertEqual(result['code'], 0, result.get('out', '') + result.get('err', ''))
        return repo, flow, result

    def test_steer_without_resume_queues_followup_and_restarts_fresh(self):
        adapter = self._nonresume_adapter()
        repo, flow, result = self._run_nonresume_steer(adapter, '''
            from pathlib import Path
            root = Path(__file__).parent
            follow = 'NEW DIRECTION' in prompt
            tag = tag or 's1'
            emit({'kind': 'session', 'session_id': resume or ('sess-' + tag + ('-f' if follow else ''))})
            if not follow:
                (root / 'nore-started').write_text('1')
                while not (root / 'nore-go').exists():
                    time.sleep(0.02)
                Path('a.txt').write_text('first')
            else:
                Path('a.txt').write_text(Path('a.txt').read_text() + 'second')
            emit({'kind': 'message', 'text': 'ID: ' + tag + '\\nStatus: done\\nVerification: pass'})
            emit({'kind': 'completed'})
        ''', wait=0.2)
        self.assertEqual(result['steer']['delivery'], 'queued')
        entries = self._flow_entries(flow)
        self.assertEqual(len(entries), 2)
        self.assertIsNone(entries[0]['resume'])
        self.assertIsNone(entries[1]['resume'])
        self.assertIn('NEW DIRECTION', entries[1]['prompt'])
        self.assertEqual((repo / 'a.txt').read_text(), 'firstsecond')
        self.assertEqual(result['run'].state['steps']['s1']['steers'], ['NEW DIRECTION'])

    def test_steer_replace_without_resume_cancels_and_restarts_on_files(self):
        adapter = self._nonresume_adapter()
        repo, flow, result = self._run_nonresume_steer(adapter, '''
            from pathlib import Path
            root = Path(__file__).parent
            follow = 'NEW DIRECTION' in prompt
            tag = tag or 's1'
            emit({'kind': 'session', 'session_id': resume or ('sess-' + tag + ('-f' if follow else ''))})
            if not follow:
                Path('a.txt').write_text('first')
                (root / 'nore-started').write_text('1')
                time.sleep(15)
            else:
                Path('a.txt').write_text(Path('a.txt').read_text() + 'second')
            emit({'kind': 'message', 'text': 'ID: ' + tag + '\\nStatus: done\\nVerification: pass'})
            emit({'kind': 'completed'})
        ''', replace=True)
        self.assertEqual(result['steer']['delivery'], 'delivered')
        entries = self._flow_entries(flow)
        self.assertEqual(len(entries), 2)
        self.assertIsNone(entries[0]['resume'])
        self.assertIsNone(entries[1]['resume'])
        self.assertIn('NEW DIRECTION', entries[1]['prompt'])
        self.assertEqual((repo / 'a.txt').read_text(), 'firstsecond')
        self.assertEqual(result['run'].state['steps']['s1']['steers'], ['NEW DIRECTION'])

    def test_undelivered_steer_holds_later_steps(self):
        repo = self._git_repo('repo_hold_steer')
        plan = self._plan([self._step('s1'), self._step('s2')], repo)
        state = self.root / 'hold_steer_state.json'
        run = orch.Run(plan, state, 'rholdsteer')
        run.state['steps']['s1'].update(status='DONE', steer_pending='The worker could not continue: boom')
        run.save()
        code, out, err = self._capture(run.execute, out=self._out)
        self.assertEqual(code, 1, out + err)
        self.assertEqual(run.state['steps']['s2']['status'], 'pending')
        self.assertIn('STEER s1: not delivered. The worker could not continue: boom', out)

    def test_running_status_groups_quiet_steps_without_losing_action_items(self):
        steps = [dict(step_id=str(i), status='pending', phase='', error='') for i in range(20)]
        steps.append(dict(step_id='bad', status='FAILED', phase='', error='failure' * 120))
        pending = dict(request={'command': 'command' * 100}, worker_id='w', track='live',
                       attempt_id='a', request_id='p', scope='command')
        result = dict(status='running', command='run', elapsed_sec=1, previous=None, steps=steps,
                      approvals=[dict(step_id='ask', worker_id='w', pending=pending)], run_id='r', log='',
                      steer=[dict(step_id='s', request_id='q', status='refused', reason='why' * 300)],
                      exit_code=None, error='distinct failure')
        store = rt.WorkerStore(None, 'r', 'w')
        with patch.object(orch, 'lookup', return_value=store):
            text = detach.format_status(result)
        self.assertIn('pending: 20', text)
        self.assertNotIn('19 pending', text)
        for detail in ('failure' * 120, 'command' * 100, 'why' * 300, 'distinct failure',
                       '--attempt-id a --request-id p', 'STEER s q: refused'):
            self.assertIn(detail, text)
        self.assertEqual(len(result['steps']), 21)

    def test_review_diff_scoped_bounded_and_untracked(self):
        repo = self._git_repo()
        step = self._step('s1', review=True, review_provider='pi', allow=['a.txt', 'new.txt'])
        run = orch.Run(self._plan([step], repo), self.root / 'state.json', 'rdiff')
        run.state['snapshots']['s1'] = orch.snapshot(cwd=repo)
        (repo / 'a.txt').write_text('updated\n')
        (repo / 'allowed.txt').write_text('out-of-scope\n')
        (repo / 'new.txt').write_text('untracked\n')
        row = dict(changed=['a.txt', 'new.txt', 'allowed.txt'])
        for make in (run.review_brief, run.rereview_brief):
            prompt = make(step, row)
            self.assertIn('+updated', prompt)
            self.assertNotIn('out-of-scope', prompt)
            self.assertIn('uncovered files directly: new.txt', prompt)
        (repo / 'a.txt').write_text('界' * 4200, encoding='utf-8')
        prompt = run.review_brief(step, row)
        self.assertNotIn('界', prompt)
        self.assertIn('uncovered files directly: a.txt, new.txt', prompt)

    def test_codex_review_inlines_scoped_scrubbed_changes(self):
        repo = self._git_repo()
        step = self._step('s1', review=True, review_provider='codex',
                          allow=['a.txt', 'new.txt', 'large.txt', 'binary.bin'])
        run = orch.Run(self._plan([step], repo), self.root / 'state.json', 'codexdiff')
        run.state['snapshots']['s1'] = orch.snapshot(cwd=repo)
        run.scrub = lambda text: text.replace('private-token', '[masked]')
        (repo / 'a.txt').write_text('tracked private-token\n')
        (repo / 'new.txt').write_text('untracked private-token\n')
        (repo / 'allowed.txt').write_text('out-of-scope\n')
        (repo / 'large.txt').write_text('界' * 4200, encoding='utf-8')
        (repo / 'binary.bin').write_bytes(b'binary-content\x00')
        changed = ['a.txt', 'new.txt', 'allowed.txt']
        for make in (run.review_brief, run.rereview_brief):
            for extra in ([], ['large.txt', 'binary.bin']):
                with self.subTest(brief=make.__name__, extra=extra):
                    prompt = make(step, dict(changed=changed + extra))
                    self.assertIn('+tracked [masked]', prompt)
                    self.assertIn('untracked [masked]', prompt)
                    self.assertIn('Do NOT run shell commands to reread covered files', prompt)
                    for excluded in ('private-token', 'out-of-scope', '界', 'binary-content'):
                        self.assertNotIn(excluded, prompt)
                    if extra:
                        self.assertIn('Inspect only these uncovered files', prompt)
                        self.assertIn('direct read: large.txt, binary.bin', prompt)
                    else:
                        self.assertIn('All scoped changes are included below', prompt)
                        self.assertNotIn('git diff', prompt)

    def test_short_context_requires_known_bounded_usage(self):
        self.assertTrue(orch._short_context(dict(total_tokens=32000)))
        self.assertTrue(orch._short_context(dict(input_tokens=30000, cached_tokens=29000,
                                                 output_tokens=500), 'codex'))
        self.assertTrue(orch._short_context(dict(input_tokens=500, output_tokens=200), 'claude'))
        self.assertTrue(orch._short_context(dict(input_tokens=500, output_tokens=200,
                                                 cached_tokens=1000), 'pi'))
        self.assertTrue(orch._short_context(dict(input_tokens=500, output_tokens=200,
                                                 cache_creation_tokens=1000), 'claude'))
        for usage in (None, {}, dict(input_tokens=5), dict(total_tokens=True),
                      dict(total_tokens=32001), dict(input_tokens=10, output_tokens=3,
                      cached_tokens=20000, cache_creation_tokens=12000),
                      dict(input_tokens=10, output_tokens=3, cached_tokens=True)):
            self.assertFalse(orch._short_context(usage))

    def test_pi_review_reads_files_without_shell(self):
        for provider in ('pi/test-model', 'claude/test-model', 'agy/test-model'):
            with self.subTest(provider=provider):
                step = self._step('s1', review=True, review_provider=provider)
                plan = self._plan([step], self.root)
                run = orch.Run(plan, self.root / 'state.json', 'rbrief')
                row = dict(changed=['a.txt'])
                for prior in ('', 'check again'):
                    prompt = run.review_brief(step, row, prior)
                    self.assertNotIn('git diff', prompt)
                    self.assertIn('Read the changed files directly', prompt)
                    self.assertIn('a.txt', prompt)
        step = self._step('s1', review=True, review_provider='codex/test-model')
        run = orch.Run(self._plan([step], self.root), self.root / 'state.json', 'rbrief')
        self.assertIn('git diff', run.review_brief(step, dict(changed=['a.txt'])))

    def test_current_terminates_orphan_on_crashed_liveness(self):
        store = rt.WorkerStore(None, 'rcrash', 'wcrash')
        store.write_state(dict(status=rt.RUNNING, attempt_id='a1',
                               pid=4321, pid_start_time='start-token'))
        with patch.object(orch, '_terminate_saved_child') as terminate:
            state = orch.current(store, {'attempt_id': 'a1'})
        self.assertEqual(state['status'], rt.CRASHED)
        self.assertEqual(store.read_state()['status'], rt.CRASHED)
        terminate.assert_called_once()
        self.assertEqual(terminate.call_args.args[0]['pid'], 4321)

    def _review_flow_script(self, log=None):
        return self._script('''
            emit({'kind': 'usage', 'input_tokens': 21, 'output_tokens': 8,
                  'cached_tokens': 10, 'cache_creation_tokens': 4})
            if tag == 's1':
                with open('a.txt', 'w', encoding='utf-8') as f:
                    f.write('impl')
                emit({'kind': 'session', 'session_id': 'sess-impl'})
                emit({'kind': 'message',
                      'text': 'ID: s1\\nStatus: done\\nVerification: pass'})
                emit({'kind': 'completed'})
            elif tag == 's1-rev1':
                emit({'kind': 'session', 'session_id': 'sess-review'})
                emit({'kind': 'message',
                      'text': 'ID: s1-rev1\\nStatus: needs-fix\\nFindings: fix it'})
                emit({'kind': 'completed'})
            elif tag == 's1-fix1':
                with open('a.txt', 'w', encoding='utf-8') as f:
                    f.write('fixed')
                emit({'kind': 'session', 'session_id': 'sess-fix'})
                emit({'kind': 'message',
                      'text': 'ID: s1-fix1\\nStatus: done\\nVerification: pass'})
                emit({'kind': 'completed'})
            elif tag == 's1-rev2':
                emit({'kind': 'session',
                      'session_id': resume or 'sess-review-fresh'})
                emit({'kind': 'message', 'text': 'ID: s1-rev2\\nStatus: pass'})
                emit({'kind': 'completed'})
            else:
                emit({'kind': 'completed', 'is_error': True})
        ''', log=log)

    def _verify_script(self, log):
        path = self.root / 'verify.py'
        path.write_text(
            "from pathlib import Path\n"
            "with Path(%r).open('a', encoding='utf-8') as f:\n"
            "    f.write('verify\\n')\n" % str(log),
            encoding='utf-8',
        )
        return [sys.executable, str(path)]

    def test_slow_launch_recovers_same_worker(self):
        repo = self._git_repo()
        plan = self._plan([self._step('s1')], repo)
        state = self.root / 'slow.json'
        FakeAdapter.script = str(self._script('''
            emit({'kind': 'message', 'text': 'ID: s1\\nStatus: done\\nVerification: pass'})
            emit({'kind': 'completed'})
        '''))

        def slow_launch(python, target, path, store, env=None):
            self.assertEqual(target, str(Path(orch.__file__).with_name('supervisor.py').resolve()))
            self.launcher(python, target, path, store, env=env)
            raise TimeoutError('slow startup')

        with patch.object(orch, 'launch_detached_supervisor', side_effect=slow_launch):
            code, out, err = self._capture(orch.Run(plan, state, 'rslow').execute, out=self._out)
        self.assertEqual(code, 124, out + err)
        restarted = orch.Run(plan, state)
        self.assertEqual(restarted.state['steps']['s1']['status'], 'launching')
        code, out, err = self._capture(restarted.execute, out=self._out)
        self.assertEqual(code, 0, out + err)
        self.assertEqual(len(self.launcher.threads), 1)

    def test_profile_failure_leaves_run_pending(self):
        plan = self._plan([self._step('s1')], self._git_repo())
        state = self.root / 'profile.json'
        with patch.object(orch, 'resolve_profile', side_effect=orch.ProfileError('invalid profile')):
            code, out, err = self._capture(orch.Run(plan, state, 'rprofile').execute, out=self._out)
        self.assertEqual(code, 1, out + err)
        self.assertIn('s1 pending: invalid profile', out)
        row = orch.Run(plan, state).state['steps']['s1']
        self.assertEqual(row['status'], 'pending')
        self.assertFalse(row.get('attempt_id'))

    def test_notify_profile_error_is_recorded_and_run_still_prints_summary(self):
        repo = self._git_repo()
        plan = self._plan([self._step('s1')], repo)
        state = self.root / 'notify_profile.json'
        FakeAdapter.script = str(self._script('''
            emit({'kind': 'message', 'text': 'ID: s1\\nStatus: done\\nVerification: pass'})
            emit({'kind': 'completed'})
        '''))
        with patch.object(orch, 'send', side_effect=orch.ProfileError('bad profile')):
            code, out, err = self._capture(
                orch.Run(plan, state, 'rnotify').execute, 'agent-x', out=self._out)
        self.assertEqual(code, 0, out + err)
        self.assertIn('RUN: rnotify | completed | steps: 1/1', out)
        self.assertIn('ALL_DONE', out)
        self.assertEqual(orch.Run(plan, state).state['notify_error'], 'bad profile')

    def test_batch_rejects_dangerous_mode_before_launch_and_preserves_timeout(self):
        brief = self.root / 'brief.txt'
        brief.write_text('task', encoding='utf-8')
        args = Namespace(spec=self.root / 'batch.json', state=self.root / 'state.json',
                         run_id='rbad', timeout=1)
        step = self._step('s1', kind='impl', brief_file=str(brief), cwd=str(self._git_repo()),
                          mode='bypassPermissions')
        args.spec.write_text(json.dumps({'batch_index': 1, 'steps': [step]}), encoding='utf-8')
        code, out, err = self._capture(orch.cmd_run_batch, args)
        self.assertEqual(code, 2, out + err)
        self.assertIn('s1 pending', out)
        self.assertIn('global opt-in', err)
        self.assertFalse(orch.Batch(args).steps['s1'].get('attempt_id'))
        profile = dict(provider='fake', args=[], allow_dangerous=True)
        with patch.object(orch, 'resolve_profile', return_value=profile), \
                patch.object(orch, 'launch_detached_supervisor', side_effect=TimeoutError):
            code, out, err = self._capture(orch.cmd_run_batch, args)
        self.assertEqual(code, 124, out + err)
        self.assertEqual(orch.Batch(args).steps['s1']['status'], 'launching')

    def test_depends_on_rejected_in_run_and_batch(self):
        repo = self._git_repo()
        brief = self.root / 'batch_brief.txt'
        brief.write_text('[STEP_ID: s1]\ndo', encoding='utf-8')
        batch_spec = self.root / 'batch.json'
        batch_spec.write_text(json.dumps({
            'batch_index': 1,
            'steps': [{'step_id': 's1', 'kind': 'impl', 'title': 't',
                       'provider': 'fake', 'brief_file': str(brief),
                       'cwd': str(repo), 'depends_on': ['other']}],
        }), encoding='utf-8')
        batch_args = Namespace(run_id='rb', spec=batch_spec,
                               state=self.root / 'batch_state.json', timeout=5)
        with self.assertRaises(ValueError):
            orch.Batch(batch_args)
        code, out, err = self._capture(orch.cmd_run_batch, batch_args)
        self.assertEqual(code, 2)
        self.assertIn('depends_on is not supported', err)

        plan = self._plan([self._step('s1', depends_on=['other'])], repo, 'bad_plan.json')
        with self.assertRaises(ValueError):
            orch.Run(plan, self.root / 'bad_state.json')
        code, out, err = self._capture(
            orch.cmd_run,
            Namespace(plan=plan, state=self.root / 'bad_state.json',
                      run_id='rr', dry_run=False, notify_agent=None))
        self.assertEqual(code, 2)
        self.assertIn('depends_on is not supported', err)

    def test_fix_limit_precedence_and_legacy_state(self):
        plan = dict(cwd=str(self.root), steps=[self._step('s1')])
        state = self.root / 'state.json'
        config = self.home / 'profiles.json'
        config.write_text(json.dumps({'settings': {'fix_cycles': 4}}))
        self.assertEqual(orch.Run(plan, state).state['fix_cycles'], 4)
        for bad in (False, 0, 'until-agreed', '2', 2.0, None):
            with self.assertRaisesRegex(orch.ProfileError, 'fix_cycles'):
                orch.Run(dict(plan, fix_cycles=bad), state)
        plan['fix_cycles'] = 12
        run = orch.Run(plan, state)
        self.assertEqual(run.state.pop('fix_cycles'), 12)
        run.save()
        self.assertEqual(orch.Run(plan, state).state['fix_cycles'], 1)

    def _two_fix_run(self, final='pass', final_review=3):
        repo = self._git_repo()
        self.flow_log = self.root / 'flow.jsonl'
        orch.ADAPTERS['claude'] = FakeAdapter
        FakeAdapter.script = str(self._script('''
            emit({'kind': 'session', 'session_id': resume or 'session-' + tag})
            if '-rev' in tag:
                status = %r if tag == 's1-rev%d' else 'needs-fix'
                reply = 'Status: ' + status + '\\nFindings: ' + ('none' if status == 'pass' else tag)
            else:
                with open('a.txt', 'w') as f:
                    f.write(tag)
                reply = 'Status: done\\nVerification: pass'
            emit({'kind': 'message', 'text': 'ID: ' + tag + '\\n' + reply})
            emit({'kind': 'completed'})
        ''' % (final, final_review), log=self.flow_log))
        step = self._step('s1', allow=['a.txt'], require_change=True, verify_cmd=['verify'],
                          review=True, review_provider='claude')
        return orch.Run(self._plan([step], repo), self.root / 'state.json', 'rfix')

    def test_until_pass_continues_past_five_fixes(self):
        (self.home / 'profiles.json').write_text(json.dumps({'settings': {'fix_cycles': 'until-pass'}}))
        run = self._two_fix_run(final_review=7)
        with patch.object(orch, 'run_verify', return_value=(0, '')):
            code, out, err = self._capture(run.execute, out=self._out)
        self.assertEqual(code, 0, out + err)
        tags = [json.loads(line)['tag'] for line in self.flow_log.read_text().splitlines()]
        self.assertEqual(tags[-2:], ['s1-fix6', 's1-rev7'])

    def test_second_fix_verify_failure_stops_before_review(self):
        run = self._two_fix_run()
        with patch.object(orch, 'run_verify', side_effect=[(0, ''), (0, ''), (1, 'bad')]):
            code, out, err = self._capture(run.execute, out=self._out)
        self.assertEqual(code, 1, out + err)
        self.assertIn('verify_cmd failed', out)
        row = run.state['steps']['s1']
        self.assertEqual(row['verify_rc'], 1)
        self.assertFalse(row['rereview_agent_id'])
        self.assertEqual(row['past_fixes'][0]['verify_done_phase'], 'fix-1')

    def _resume_verified(self, phase, *, fix_done=False, review=True, state_in_repo=False):
        run = self._two_fix_run()
        if state_in_repo:
            run = orch.Run(run.plan_path, Path(run.cwd) / 'state.json', 'rfix')
        if not review:
            step = self._step('s1', allow=['a.txt'], verify_cmd=['verify'])
            run = orch.Run(self._plan([step], run.cwd), Path(run.cwd) / 'state.json', 'rfix')
        save = run.save

        def crash_after_result():
            save()
            row = run.state['steps']['s1']
            if row.get('verify_done_phase') == phase and row['fix_done'] == fix_done:
                raise KeyboardInterrupt

        def verify(*args, **kwargs):
            path = Path(run.cwd) / 'a.txt'
            path.write_text('verified ' + path.read_text())
            return 0, ''

        with patch.object(run, 'save', crash_after_result), patch.object(orch, 'run_verify', verify):
            with self.assertRaises(KeyboardInterrupt):
                run.execute(out=self._out)
        return orch.Run(run.plan_path, run.state_path)

    def _assert_edit_fails_verify(self, phase, **kwargs):
        run = self._resume_verified(phase, **kwargs)
        (Path(run.cwd) / 'a.txt').write_text('edited')
        with patch.object(orch, 'run_verify', return_value=(1, 'bad')) as verify:
            code, out, err = self._capture(run.execute, out=self._out)
        verify.assert_called_once()
        self.assertEqual(code, 1, out + err)
        self.assertIn('verify_cmd failed', out)
        self.assertEqual(run.state['steps']['s1']['status'], 'FAILED')

    def test_edit_after_impl_verification(self):
        self._assert_edit_fails_verify('impl')

    def test_edit_after_first_fix_verification(self):
        self._assert_edit_fails_verify('fix-1')

    def test_edit_after_second_fix_done(self):
        self._assert_edit_fails_verify('fix-2', fix_done=True)

    def test_edit_before_finish_without_review(self):
        self._assert_edit_fails_verify('impl', review=False)

    def test_verified_command_writes_and_saved_state_do_not_repeat_verify(self):
        run = self._resume_verified('impl', review=False)
        with patch.object(orch, 'run_verify') as verify:
            code, out, err = self._capture(run.execute, out=self._out)
        verify.assert_not_called()
        self.assertEqual(code, 0, out + err)

    def test_clean_fix_done_resume_with_state_in_repo_skips_verify(self):
        run = self._resume_verified('fix-2', fix_done=True, state_in_repo=True)
        with patch.object(orch, 'run_verify') as verify:
            code, out, err = self._capture(run.execute, out=self._out)
        verify.assert_not_called()
        self.assertEqual(code, 0, out + err)

    def test_out_of_scope_edit_after_fix_done_precedes_verify(self):
        run = self._resume_verified('fix-1', fix_done=True)
        (Path(run.cwd) / 'other.txt').write_text('edited')
        with patch.object(orch, 'run_verify') as verify:
            code, out, err = self._capture(run.execute, out=self._out)
        verify.assert_not_called()
        self.assertEqual(code, 3, out + err)
        self.assertIn('UNEXPECTED: other.txt', out)

    def test_crash_after_failed_verify_save_does_not_repeat_command(self):
        run = self._two_fix_run()
        save = run.save

        def crash_after_result():
            save()
            if run.state['steps']['s1'].get('verify_rc') == 3:
                raise KeyboardInterrupt

        with patch.object(run, 'save', crash_after_result), \
                patch.object(orch, 'run_verify', return_value=(3, 'bad')) as verify:
            with self.assertRaises(KeyboardInterrupt):
                run.execute(out=self._out)
            resumed = orch.Run(run.plan_path, run.state_path)
            self.assertTrue(resumed.state['steps']['s1']['verify_fix_pending'])
            code, out, err = self._capture(resumed.execute, out=self._out)
            self.assertEqual(code, 1, out + err)
            self.assertEqual(verify.call_count, 2)
            self.assertEqual(len(self.flow_log.read_text().splitlines()), 2)
            self.assertEqual(resumed.state['steps']['s1']['status'], 'FAILED')
            self._capture(orch.Run(run.plan_path, run.state_path).execute, out=self._out)
            self.assertEqual(verify.call_count, 2)

    def test_resume_after_second_fix_verify_timeout(self):
        (self.home / 'profiles.json').write_text(json.dumps({'settings': {'fix_cycles': 'until-pass'}}))
        run = self._two_fix_run()
        self.assertEqual(run.state['fix_cycles'], 'until-pass')
        with patch.object(orch, 'run_verify', side_effect=[(0, ''), (0, ''), (124, 'timeout')]):
            code, out, err = self._capture(run.execute, out=self._out)
        self.assertEqual(code, 124, out + err)
        resumed = orch.Run(run.plan_path, run.state_path)
        row = resumed.state['steps']['s1']
        self.assertNotIn('verify_started', row)
        self.assertEqual(row['verify_rc'], 124)
        self.assertFalse(row['rereview_agent_id'])
        with patch.object(orch, 'run_verify', return_value=(0, '')) as verify:
            code, out, err = self._capture(resumed.execute, out=self._out)
        verify.assert_called_once()
        self.assertEqual(code, 0, out + err)
        self.assertEqual(row['verify_done_phase'], 'fix-2')
        tags = [json.loads(line)['tag'] for line in self.flow_log.read_text().splitlines()]
        self.assertEqual(tags, ['s1', 's1-rev1', 's1-fix1', 's1-rev2', 's1-fix2', 's1-rev3'])

    def test_interrupted_second_verify_is_not_repeated(self):
        run = self._two_fix_run()
        with patch.object(orch, 'run_verify', side_effect=[(0, ''), (0, ''), KeyboardInterrupt]):
            with self.assertRaises(KeyboardInterrupt):
                run.execute(out=self._out)
        resumed = orch.Run(run.plan_path, run.state_path)
        self.assertEqual(resumed.state['steps']['s1']['verify_started'], 'fix-2')
        with patch.object(orch, 'run_verify') as verify:
            code, out, err = self._capture(resumed.execute, out=self._out)
        verify.assert_not_called()
        self.assertEqual(code, 1, out + err)
        self.assertIn('verify_cmd interrupted', out)

    def test_resume_after_second_verify_uses_latest_findings(self):
        run = self._two_fix_run()
        original = run.start_rereview

        def interrupt(step, row):
            if row.get('past_fixes'):
                raise KeyboardInterrupt
            original(step, row)

        with patch.object(run, 'start_rereview', interrupt), patch.object(
                orch, 'run_verify', return_value=(0, '')) as verify:
            with self.assertRaises(KeyboardInterrupt):
                run.execute(out=self._out)
        self.assertEqual(verify.call_count, 3)
        (self.home / 'profiles.json').write_text(json.dumps({'settings': {'fix_cycles': 1}}))
        resumed = orch.Run(run.plan_path, run.state_path)
        self.assertEqual(resumed.state['fix_cycles'], 2)
        with patch.object(orch, 'run_verify') as verify:
            code, out, err = self._capture(resumed.execute, out=self._out)
        verify.assert_not_called()
        self.assertEqual(code, 0, out + err)
        calls = [json.loads(line) for line in self.flow_log.read_text().splitlines()]
        self.assertEqual([c['tag'] for c in calls],
                         ['s1', 's1-rev1', 's1-fix1', 's1-rev2', 's1-fix2', 's1-rev3'])
        for call in calls[-2:]:
            self.assertIn('Findings: s1-rev2', call['prompt'])
        for call in calls[1::2]:
            self.assertIn(run.state['snapshots']['s1']['head'], call['prompt'])
        row = resumed.state['steps']['s1']
        self.assertEqual(row['stats']['findings'], 2)
        workers = cli.api._run_workers(run.run_id, row)
        self.assertEqual(len(workers), 6)
        for worker in workers:
            self.assertTrue(orch.archived(orch.lookup(worker['worker_id'], run.run_id)))

    def test_legacy_fix_and_rereview_resume_only_once(self):
        run = self._two_fix_run()
        original = run.check_fix_files

        def stop_after_verify(step, row):
            if row.get('verify_done_phase') == 'fix-1':
                raise KeyboardInterrupt
            original(step, row)

        with patch.object(run, 'check_fix_files', stop_after_verify), patch.object(
                orch, 'run_verify', return_value=(0, '')):
            with self.assertRaises(KeyboardInterrupt):
                run.execute(out=self._out)
        state = json.loads(run.state_path.read_text())
        state.pop('fix_cycles')
        state['steps']['s1'].pop('verified_snapshot')
        state['steps']['s1']['verify_done_phase'] = 'fix'
        run.state_path.write_text(json.dumps(state))
        resumed = orch.Run(run.plan_path, run.state_path)
        with patch.object(orch, 'run_verify') as verify, patch.object(
                resumed, 'run_rereview', side_effect=KeyboardInterrupt):
            with self.assertRaises(KeyboardInterrupt):
                resumed.execute(out=self._out)
        verify.assert_not_called()
        state = json.loads(run.state_path.read_text())
        state.pop('fix_cycles')
        state['steps']['s1']['verify_done_phase'] = 'fix'
        run.state_path.write_text(json.dumps(state))
        resumed = orch.Run(run.plan_path, run.state_path)
        code, out, err = self._capture(resumed.execute, out=self._out)
        self.assertEqual(code, 1, out + err)
        self.assertIn('re-review still needs-fix', out)
        self.assertEqual(len(self.flow_log.read_text().splitlines()), 4)

    def test_last_review_still_needs_fix(self):
        run = self._two_fix_run('needs-fix')
        with patch.object(orch, 'run_verify', return_value=(0, '')):
            code, out, err = self._capture(run.execute, out=self._out)
        self.assertEqual(code, 1, out + err)
        self.assertIn('re-review still needs-fix', out)
        self.assertEqual(len(self.flow_log.read_text().splitlines()), 6)

    def test_run_verify_review_fix_rereview_reuses_session(self):
        repo = self._git_repo()
        log = self.root / 'flow_log.jsonl'
        verify_log = self.root / 'verify.log'
        FakeAdapter.script = str(self._review_flow_script(log=log))
        plan = self._plan([
            self._step('s1', allow=['a.txt'], verify_cmd=self._verify_script(verify_log),
                       review=True, review_provider='claude'),
        ], repo, 'flow_plan.json')
        orch.ADAPTERS['claude'] = FakeAdapter
        state_path = self.root / 'flow_state.json'
        run = orch.Run(plan, state_path, run_id='rflow')
        code, out, err = self._capture(run.execute, out=self._out)
        self.assertEqual(code, 0, out + err)
        self.assertIn('ALL_DONE', out)
        self.assertIn('VERIFY: pass', out)
        self.assertIn('REVIEW: pass (after fix, reused)', out)
        state = json.loads(state_path.read_text(encoding='utf-8'))
        row = state['steps']['s1']
        self.assertEqual(row['status'], 'DONE')
        self.assertTrue(state['finished'])
        self.assertEqual(state['stop_reason'], 'completed')
        self.assertEqual(row['verify_rc'], 0)
        self.assertEqual(row['changed'], ['a.txt'])
        self.assertEqual(row['fix_changed'], ['a.txt'])
        self.assertEqual(row['review_status'], 'pass')
        self.assertEqual(row['rereview_agent_id'], row['review_agent_id'])
        self.assertTrue(row['rereview_done'])
        self.assertTrue(row['read_only'])
        reviewer = orch.lookup(row['review_agent_id'])
        launches = list(reviewer.worker_dir.glob('launch-*.json'))
        self.assertEqual(len(launches), 2)
        for path in launches:
            self.assertTrue(json.loads(path.read_text())['spec']['read_only'])
        self.assertEqual(verify_log.read_text(encoding='utf-8').splitlines(),
                         ['verify', 'verify'])
        records = [json.loads(line) for line in log.read_text(encoding='utf-8').splitlines()]
        self.assertEqual([r['tag'] for r in records],
                         ['s1', 's1-rev1', 's1-fix1', 's1-rev2'])
        self.assertIsNone(records[1]['resume'])
        self.assertEqual(records[2]['resume'], 'sess-impl')
        self.assertEqual(row['agent_id'], row['fix_agent_id'])
        self.assertEqual(sum(m['cache_creation_tokens'] for m in row['stats']['tokens'].values()), 16)
        self.assertEqual(records[3]['resume'], 'sess-review')
        self.launcher.wait_idle()

    def test_fix_checks_session_and_permission_before_launch(self):
        repo = self._git_repo()
        FakeAdapter.script = str(self._review_flow_script())
        orch.ADAPTERS['claude'] = FakeAdapter
        plan = self._plan([self._step('s1', allow=['a.txt'], review=True, review_provider='claude')], repo)
        run = orch.Run(plan, self.root / 'state.json', 'rpermissions')
        select = run.fix_session

        def change_permissions(row):
            worker = select(row)
            self.assertTrue(worker)
            store = orch.lookup(worker, run.run_id)
            state = store.read_state()
            with patch.object(orch, 'archived', return_value=True):
                self.assertIsNone(select(row))
            for fields in (dict(status=rt.RUNNING), dict(session_id=None), dict(read_only=True),
                           dict(usage=None), dict(usage={'total_tokens': 32001})):
                with patch.object(rt.WorkerStore, 'read_state', return_value=dict(state, **fields)):
                    self.assertIsNone(select(row))
            saved = orch.config(store, state['attempt_id'])
            saved['permissions']['granted'] = 'previous-grant'
            atomic_write_json(store.worker_dir / ('launch-' + state['attempt_id'] + '.json'), saved)
            return worker

        with patch.object(run, 'fix_session', side_effect=change_permissions):
            code, out, err = self._capture(run.execute, out=self._out)
        self.assertEqual(code, 0, out + err)
        row = run.state['steps']['s1']
        self.assertNotEqual(row['agent_id'], row['fix_agent_id'])
        self.assertEqual(sum(a['phase'] == 'fix' for a in row['attempts']), 1)

    def test_fix_resume_failure_never_relaunches(self):
        repo = self._git_repo()
        log = self.root / 'failed.jsonl'
        script = self._review_flow_script(log=log)
        script.write_text(script.read_text().replace("elif tag == 's1-fix1':",
                          "elif tag == 's1-fix1' and not resume:"))
        FakeAdapter.script = str(script)
        orch.ADAPTERS['claude'] = FakeAdapter
        plan = self._plan([self._step('s1', allow=['a.txt'], review=True, review_provider='claude')], repo)
        run = orch.Run(plan, self.root / 'state.json', 'rfailed')
        code, out, err = self._capture(run.execute, out=self._out)
        self.assertNotEqual(code, 0, out + err)
        calls = [json.loads(line) for line in log.read_text().splitlines()]
        self.assertEqual([c['resume'] for c in calls if c['tag'] == 's1-fix1'], ['sess-impl'])
        self.assertEqual((repo / 'a.txt').read_text(), 'impl')

    def test_run_rereview_falls_back_to_fresh_session(self):
        repo = self._git_repo()
        log = self.root / 'fallback_log.jsonl'
        verify_log = self.root / 'fallback_verify.log'
        FakeAdapter.script = str(self._review_flow_script(log=log))
        plan = self._plan([
            self._step('s1', allow=['a.txt'], verify_cmd=self._verify_script(verify_log),
                       review=True, review_provider='claude'),
        ], repo, 'fallback_plan.json')
        orch.ADAPTERS['claude'] = FakeAdapter
        state_path = self.root / 'fallback_state.json'
        run = orch.Run(plan, state_path, run_id='rfallback')
        original = orch.Run.start_rereview

        def clear_reviewer_session(run_obj, step, row, fresh=False):
            if not fresh:
                store = orch.lookup(row['review_agent_id'], run_obj.run_id)
                review_state = store.read_state()
                review_state['session_id'] = None
                store.write_state(review_state)
            return original(run_obj, step, row, fresh)

        with patch.object(orch.Run, 'start_rereview', clear_reviewer_session):
            code, out, err = self._capture(run.execute, out=self._out)
        self.assertEqual(code, 0, out + err)
        self.assertIn('REVIEW: pass (after fix, fresh)', out)
        state = json.loads(state_path.read_text(encoding='utf-8'))
        row = state['steps']['s1']
        self.assertEqual(row['status'], 'DONE')
        self.assertNotEqual(row['rereview_agent_id'], row['review_agent_id'])
        records = [json.loads(line) for line in log.read_text(encoding='utf-8').splitlines()]
        rev2 = [r for r in records if r['tag'] == 's1-rev2']
        self.assertEqual(len(rev2), 1)
        self.assertIsNone(rev2[0]['resume'])
        self.launcher.wait_idle()

    def test_verify_repair_limit_resume_reuses_session_with_redacted_tail(self):
        repo = self._git_repo()
        log = self.root / 'launches.jsonl'
        FakeAdapter.script = str(self._review_flow_script(log))
        plan = self._plan([self._step('s1', allow=['a.txt'], verify_cmd=['check'])], repo)
        state = self.root / 'state.json'
        secret = 'private-check-token'
        output = 'discard-me' + 'x' * 5000 + '\nfailed assertion ' + secret
        with patch.dict(os.environ, TEST_API_TOKEN=secret), \
                patch.object(orch.usage, 'check_budget', side_effect=[('', []), ('limit', []), ('', [])]), \
                patch.object(orch, 'run_verify', side_effect=[(3, output), (0, '')]) as verify:
            self.assertEqual(cli.api.run(plan, state)['status'], 'limit')
            row = json.loads(state.read_text())['steps']['s1']
            self.assertNotIn(secret, row['verify_fix_pending'])
            self.assertFalse(row.get('verify_fix_used'))
            self.assertEqual(cli.api.run(plan, state)['status'], 'completed')
            self.assertEqual(verify.call_count, 2)
        first, repair = [json.loads(line) for line in log.read_text().splitlines()]
        self.assertEqual((first['tag'], repair['tag'], repair['resume']), ('s1', 's1', 'sess-impl'))
        self.assertIn('rc 3', repair['prompt'])
        self.assertIn('failed assertion', repair['prompt'])
        self.assertNotIn(secret, repair['prompt'])
        self.assertNotIn('discard-me', repair['prompt'])

    def test_verify_repair_excludes_infrastructure_and_child(self):
        run = self._two_fix_run()
        for rc in (124, 127, 130, -15):
            with self.subTest(rc=rc), patch.object(orch, 'run_verify', return_value=(rc, 'error')):
                row = dict(phase='impl', status='RUNNING')
                with self.assertRaises(orch.RunError):
                    run.verify_step(run.steps[0], row)
                self.assertNotIn('verify_fix_pending', row)
        self.assertFalse(run._queue_verify_fix({'child': True}, {'phase': 'impl'}, 1, 'bad'))

    def test_failed_verifier_cannot_expand_repair_scope(self):
        run = self._two_fix_run()

        def fail(*args, **kwargs):
            (Path(run.cwd) / 'outside.txt').write_text('unexpected')
            return 1, 'bad'

        with patch.object(orch, 'run_verify', side_effect=fail):
            code, out, _ = self._capture(run.execute, out=self._out)
        self.assertNotEqual(code, 0)
        self.assertIn('file check failed', out)
        self.assertEqual(len(self.flow_log.read_text().splitlines()), 1)

    def test_run_verify_cmd_failure_marks_step_failed(self):
        repo = self._git_repo()
        script = self._script('''
            with open('a.txt', 'w', encoding='utf-8') as f:
                f.write('impl')
            emit({'kind': 'session', 'session_id': 'sess-fail'})
            emit({'kind': 'message',
                  'text': 'ID: s1\\nStatus: done\\nVerification: pass'})
            emit({'kind': 'completed'})
        ''')
        FakeAdapter.script = str(script)
        plan = self._plan([
            self._step('s1', allow=['a.txt'],
                       verify_cmd=[sys.executable, '-c', 'import sys; print("bad"); sys.exit(3)']),
        ], repo, 'fail_plan.json')
        state_path = self.root / 'fail_state.json'
        run = orch.Run(plan, state_path, run_id='rfail')
        code, out, err = self._capture(run.execute, out=self._out)
        self.assertEqual(code, 1)
        self.assertIn('verify_cmd failed', out)
        state = json.loads(state_path.read_text(encoding='utf-8'))
        row = state['steps']['s1']
        self.assertEqual(row['status'], 'FAILED')
        self.assertEqual(row['verify_rc'], 3)
        self.assertTrue(row['verify_fix_used'])
        self.assertEqual([a['phase'] for a in row['attempts']], ['impl', 'impl'])
        self.assertFalse(state['finished'])
        self.assertEqual(state['stop_reason'], 'failed')
        self.launcher.wait_idle()

    def test_run_verify_cmd_timeout_and_missing_executable(self):
        with patch('subprocess.Popen') as spawn:
            self.assertEqual(orch.run_verify(['dir/unsafe'], self.root)[0], 127)
            spawn.assert_not_called()
        rc, out = orch.run_verify([sys.executable, '-c', 'import time; time.sleep(5)'],
                                  self.root, timeout=0.1)
        self.assertEqual(rc, 124)
        self.assertIn('timeout', out)
        rc, out = orch.run_verify(['definitely-missing-command-xyz'], self.root, timeout=5)
        self.assertEqual(rc, 127)

    def test_budget_pause_and_resume_with_cached_quota(self):
        plan = self._plan([self._step('first'), self._step('second')], self.root)
        state = self.root / 'state.json'
        config = {'settings': {'budget': {'providers': {'fake': {'5h': {'tokens': 10}}}}}}
        (self.home / 'profiles.json').write_text(json.dumps(config), encoding='utf-8')
        ledger = self.home / 'usage'
        ledger.mkdir()
        record = ledger / 'attempt.json'
        record.write_text(json.dumps(dict(provider='fake', ended_at=time.time(),
                                          input_tokens=8, output_tokens=2)), encoding='utf-8')
        with patch.object(orch.usage, 'load_and_run_usage_probes', return_value=[]) as probes, \
                patch.object(orch.Run, 'run_step', side_effect=lambda step, row: row.update(status='DONE')) as launch:
            result = cli.api.run(plan, state, run_id='budget')
            self.assertEqual(result['status'], 'limit')
            self.assertFalse(result['finished'])
            self.assertEqual(result['steps'][0]['status'], 'pending')
            self.assertEqual(detach._outcome(state, 0), 'limit')
            self.assertEqual(detach.snapshot(state)['status'], 'limit')
            launch.assert_not_called()
            record.unlink()
            result = cli.api.run(plan, state)
            self.assertTrue(result['finished'])
            self.assertEqual(launch.call_count, 2)
            probes.assert_called_once()

    def test_api_probe_home_follows_only_relocated_roots(self):
        plan = dict(cwd=str(self.root), steps=[self._step('first')], max_usage=75)
        other = self.root / 'isolated'
        other.mkdir()
        for index, (kwargs, expected) in enumerate((
                (dict(env={'EXTRA': '1'}), None),
                (dict(home=other), str(other / '.liteorche')),
                (dict(env={'LITEORCHE_HOME': str(other)}), str(other)))):
            with self.subTest(kwargs=kwargs), \
                    patch.object(orch.usage, 'load_and_run_usage_probes', return_value=[]) as probes:
                result = cli.api.run(plan, self.root / f'state{index}.json',
                                     run_id=f'probe{index}', **kwargs)
                self.assertEqual(result['status'], 'limit')
                probes.assert_called_once()
                self.assertEqual(probes.call_args.kwargs['home'], expected)
                self.assertTrue(probes.call_args.kwargs['strict'])

    def test_usage_checker_shares_claude_profile_with_target_mapping(self):
        for name, data in {
            'profiles.json': {'profiles': {'linked': dict(provider='pi', model='anthropic/model')}},
            '.claude/.credentials.json': {'claudeAiOauth': {'accessToken': 'local'}},
            '.claude/.claude.json': {'oauthAccount': dict(accountUuid='u', organizationUuid='o')},
            '.pi/agent/auth.json': {'anthropic': dict(type='oauth', access='second')},
        }.items():
            path = self.home / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(json.dumps(data), encoding='utf-8')
        profile = {'account': {'uuid': 'u'}, 'organization': {'uuid': 'o'}}
        quota = {'five_hour': {'utilization': 25, 'resets_at': '2099-01-01T00:00:00Z'}}
        run = Namespace(home=self.home, env={}, cwd=self.root, max_usage=90)
        with patch.object(orch, 'profile_home_for', return_value=self.home), \
                patch.object(orch.usage, 'load_and_run_usage_probes', self.load_probes), \
                patch.object(orch.usage, '_oauth_get', side_effect=[(profile, None), (quota, None),
                                                                   (None, 'HTTP 401')]) as get:
            reason, _ = orch._usage_checker(run)({'provider': 'linked'})
        self.assertFalse(reason, reason)
        self.assertEqual([call.args[1] for call in get.call_args_list], ['/api/oauth/profile', '/api/oauth/usage'])

    def test_api_and_cli_probe_path_and_home(self):
        marker = self.root / 'seen.txt'
        python = Path(sys.executable)
        code = ('import os, sys, pathlib; pathlib.Path(sys.argv[1]).write_text(os.environ["HOME"]); '
                'print(\'{"provider":"fake","remaining_percent":90}\')')
        probe = {'argv': [python.name, '-c', code, str(marker)]}
        (self.home / 'profiles.json').write_text(json.dumps({'usage_probes': [probe]}))
        plan = self._plan([self._step('first')], self.root)
        api_home = self.root / 'api-home'
        api_home.mkdir()
        env = {'HOME': str(api_home), 'PATH': str(python.parent)}
        with patch.object(orch.usage, 'load_and_run_usage_probes', self.load_probes), \
                patch.object(orch.usage, 'read_codex_local_quota', return_value=[]), \
                patch.object(orch.usage, 'read_claude_local_quota', return_value=[]), \
                patch.object(orch.usage, 'read_agy_local_quota', return_value=[]), \
                patch.object(orch.usage, 'read_grok_local_quota', return_value=[]), \
                patch.object(orch.Run, 'run_step', side_effect=lambda step, row: row.update(status='DONE')), \
                patch.dict(os.environ, HOME=str(self.home), PATH=str(self.root)):
            cli.api.run(plan, self.root / 'api.json', run_id='api-probe', env=env)
            self.assertEqual(marker.read_text(), str(api_home))
            marker.unlink()
            os.environ['PATH'] = str(python.parent)
            args = Namespace(plan=plan, state=self.root / 'cli.json', run_id='cli-probe',
                             dry_run=False, notify_agent=None)
            rc, out, err = self._capture(orch.cmd_run, args)
            self.assertEqual(rc, 0, out + err)
            self.assertEqual(marker.read_text(), str(self.home))

    def test_limit_status_saves_only_short_scrubbed_reason_and_reads_old_state(self):
        secret = 'private-test-token'
        plan = dict(cwd=str(self.root), steps=[self._step('first', env={'API_TOKEN': secret})])
        state = self.root / 'state.json'
        reason = 'limit: ' + secret + ' ' + 'x' * 400
        with patch.object(orch.usage, 'check_budget', return_value=(reason, [])):
            cli.api.run(plan, state, run_id='scrubbed')
        saved = json.loads(state.read_text(encoding='utf-8'))
        shown = saved.pop('limit_reason')
        self.assertNotIn(secret, shown)
        self.assertLessEqual(len(shown), 300)
        self.assertTrue(shown.startswith('limit:'))
        self.assertEqual(detach.snapshot(state)['error'], shown)
        state.write_text(json.dumps(saved), encoding='utf-8')
        self.assertEqual(detach.snapshot(state)['error'], '')

    def test_invalid_codex_reset_only_affects_codex_steps(self):
        sessions = self.home / '.liteorche' / '.codex' / 'sessions'
        sessions.mkdir(parents=True)
        window = dict(used_percent=10, resets_at=10**30)
        (sessions / 'rollout.jsonl').write_text(
            json.dumps({'rate_limits': {'primary': window}}), encoding='utf-8')
        good = dict(provider='claude', status='ok', remaining_percent=80)
        for index, (provider, strict) in enumerate((('claude', True), ('codex', False), ('codex', True))):
            plan = dict(cwd=str(self.root), steps=[self._step('first', provider=provider)])
            if strict:
                plan['max_usage'] = 90
            with self.subTest(provider=provider, strict=strict), \
                    patch.object(orch.usage, 'load_and_run_usage_probes', self.load_probes), \
                    patch.object(orch.usage, 'read_claude_local_quota', return_value=[good]), \
                    patch.object(orch.Run, 'run_step', side_effect=lambda step, row: row.update(status='DONE')) as launch:
                result = cli.api.run(plan, self.root / f'state{index}.json', run_id=f'quota{index}',
                                     home=self.home)
                if provider == 'codex' and strict:
                    launch.assert_not_called()
                    self.assertEqual(result['status'], 'limit')
                    self.assertIn('codex quota lookup failed', result['output'])
                else:
                    launch.assert_called_once()
                    self.assertTrue(result['finished'])
                    self.assertEqual('WARNING: codex quota lookup failed' in result['output'], provider == 'codex')

    def test_codex_quota_isolated_by_account(self):
        config = self.home / '.liteorche'
        config.mkdir(exist_ok=True)
        profiles = {name: dict(provider='codex', env={'CODEX_HOME': str(config / name)})
                    for name in ('a', 'b')}
        (config / 'profiles.json').write_text(json.dumps(dict(profiles=profiles)))
        rows = [dict(provider='codex', account=name, status='ok', remaining_percent=left)
                for name, left in [('a', 5), ('b', 90)]]
        for name in profiles:
            plan = dict(cwd=str(self.root), steps=[self._step('first', provider=name)], max_usage=98)
            with self.subTest(account=name), \
                    patch.object(orch.usage, 'load_and_run_usage_probes', return_value=rows), \
                    patch.object(orch.Run, 'run_step', side_effect=lambda step, row: row.update(status='DONE')) as launch:
                result = cli.api.run(plan, self.root / f'{name}.json', run_id=f'account-{name}', home=self.home)
                if name == 'a':
                    self.assertEqual(result['status'], 'limit')
                    self.assertIn('95% used', result['output'])
                    launch.assert_not_called()
                else:
                    self.assertTrue(result['finished'])
                    launch.assert_called_once()

    def _pi_quota_guard(self, model, prefix, upstream, auth_type='oauth'):
        config = self.home / '.liteorche'
        agent = config / '.pi' / 'agent'
        agent.mkdir(parents=True, exist_ok=True)
        auth = {prefix: dict(type=auth_type, access='test-token')}
        (agent / 'auth.json').write_text(json.dumps(auth))
        profiles = {'worker': dict(provider='pi', model=model)}
        (config / 'profiles.json').write_text(json.dumps(dict(profiles=profiles)))
        orch.usage.load_and_run_usage_probes.return_value = [
            dict(provider=upstream, account='worker', status='ok', remaining_percent=10)]
        return orch.launch_guard(home=self.home)

    def test_dsh_guard_uses_only_explicit_official_patch(self):
        config = self.home / '.liteorche'
        config.mkdir(parents=True, exist_ok=True)
        profiles = {}
        for name, provider in [('first', 'deepseek-official'), ('second', 'fireworks'), ('third', '')]:
            path = config / (name + '.yaml')
            path.write_text('- id: agent-default-model\n  config:\n    provider: ' + provider)
            profiles[name] = dict(provider='dsh', args=['--patch', str(path)])
        (config / 'profiles.json').write_text(json.dumps(dict(profiles=profiles)))
        orch.usage.load_and_run_usage_probes.return_value = [
            dict(provider='deepseek', status='ok', remaining_percent=None, balance=0)]
        guard = orch.launch_guard(home=self.home, max_usage=80)
        with self.assertRaisesRegex(ValueError, 'deepseek balance exhausted'):
            guard('first', self.root)
        guard('second', self.root)
        guard('third', self.root)

    def test_dsh_guard_model_and_inline_patches(self):
        config = self.home / '.liteorche'
        config.mkdir(parents=True, exist_ok=True)
        profiles = {}
        for name, provider in [('first', 'fireworks'), ('second', 'deepseek-official')]:
            path = config / (name + '.yaml')
            path.write_text('- id: agent-default-model\n  config:\n    provider: ' + provider)
            profiles[name] = dict(provider='dsh', model=str(path))
        spec = dict(command=['dsh'], format='text', write_args=[], model_args=['--patch', '{model}'])
        (config / 'profiles.json').write_text(json.dumps(dict(profiles=profiles, providers={'dsh': spec})))
        orch.usage.load_and_run_usage_probes.return_value = [
            dict(provider='deepseek', status='ok', remaining_percent=None, balance=0)]
        guard = orch.launch_guard(home=self.home, env={'DEEPSEEK_API_KEY': os.urandom(12).hex()}, max_usage=80)
        for prefix in ('', 'dsh/', 'dsh:'):
            guard(prefix + profiles['first']['model'] if prefix else 'first', self.root)
            with self.assertRaisesRegex(ValueError, 'deepseek balance exhausted'):
                guard(prefix + profiles['second']['model'] if prefix else 'second', self.root)

    def test_dsh_guard_follows_reported_probe_provider(self):
        config = self.home / '.liteorche'
        config.mkdir(parents=True, exist_ok=True)
        env = {'DEEPSEEK_API_KEY': os.urandom(12).hex()}
        profiles = {'worker': dict(provider='dsh')}
        wallet = dict(is_available=True, balance_infos=[dict(currency='USD', total_balance='0')])
        with patch.object(orch.usage, 'load_and_run_usage_probes', self.load_probes), \
                patch.object(orch.usage, '_oauth_get', return_value=(wallet, None)), \
                patch.object(orch.usage.subprocess, 'run') as run:
            run.return_value.returncode = 0
            for provider, left, reason in [('dsh', 20, 'dsh quota reached'),
                                           ('deepseek', 80, 'deepseek balance exhausted')]:
                probe = dict(argv=[sys.executable])
                if provider == 'deepseek':
                    probe['profile'] = 'worker'
                (config / 'profiles.json').write_text(json.dumps(dict(profiles=profiles, usage_probes=[probe])))
                run.return_value.stdout = json.dumps(dict(provider=provider, remaining_percent=left))
                guard = orch.launch_guard(home=self.home, env=env, max_usage=75)
                with self.assertRaisesRegex(ValueError, reason):
                    guard('worker', self.root)

    def test_dsh_strict_guard_blocks_failed_unidentified_probe(self):
        orch.usage.load_and_run_usage_probes.return_value = [
            dict(name='custom', provider=None, status='error', error='timeout')]
        with self.assertRaisesRegex(ValueError, 'dsh quota lookup failed'):
            orch.launch_guard(home=self.home, max_usage=80)('dsh', self.root)

    def test_pi_oauth_blocks_at_default_quota(self):
        for prefix, upstream in [('openai-codex', 'codex'), ('anthropic', 'claude')]:
            with self.subTest(prefix=prefix):
                guard = self._pi_quota_guard(prefix + '/model', prefix, upstream)
                with self.assertRaisesRegex(ValueError, upstream + ' quota reached'):
                    guard('worker', self.root)

    def test_pi_does_not_guess_quota_for_short_model_or_api_key(self):
        for model, kind in [('model', 'oauth'), ('openai-codex/model', 'api_key')]:
            with self.subTest(model=model):
                guard = self._pi_quota_guard(model, 'openai-codex', 'codex', kind)
                orch.usage.load_and_run_usage_probes.return_value.append(
                    dict(provider='codex', status='ok', remaining_percent=10))
                guard('worker', self.root)

    def test_project_only_profile_uses_default_provider_quota(self):
        local = dict(profiles={'reviewer': dict(provider='codex')})
        (self.root / '.liteorche.json').write_text(json.dumps(local))
        orch.usage.load_and_run_usage_probes.return_value = [
            dict(provider='codex', status='ok', remaining_percent=5)]
        with self.assertRaisesRegex(ValueError, 'codex quota reached.*95% used'):
            orch.launch_guard(home=self.home)('reviewer', self.root)

    def test_quota_targets_expire_with_probes(self):
        guard = orch.launch_guard(home=self.home)
        with patch.object(orch, 'load_budget', return_value=(1, {})), \
                patch.object(orch.time, 'monotonic', return_value=0) as clock, \
                patch.object(orch.usage, 'resolve_quota_target', return_value=('codex', None)) as target:
            guard('codex', self.root)
            guard('codex', self.root)
            target.assert_called_once()
            clock.return_value = 60
            guard('codex', self.root)
            self.assertEqual(target.call_count, 2)
            self.assertEqual(orch.usage.load_and_run_usage_probes.call_count, 2)

    def test_project_pi_override_does_not_change_global_quota_target(self):
        guard = self._pi_quota_guard('openai-codex/model', 'openai-codex', 'codex')
        local = dict(profiles={'worker': dict(provider='pi', model='anthropic/other')})
        (self.root / '.liteorche.json').write_text(json.dumps(local))
        with self.assertRaisesRegex(ValueError, 'codex quota reached'):
            guard('worker', self.root)

    def test_explicit_quota_rechecks_on_resume(self):
        plan = dict(cwd=str(self.root), steps=[self._step('first')], max_usage=75)
        state = self.root / 'state.json'
        good = dict(provider='fake', status='ok', remaining_percent=90)
        with patch.object(orch.usage, 'load_and_run_usage_probes', side_effect=[[], [good]]), \
                patch.object(orch.Run, 'run_step', side_effect=lambda step, row: row.update(status='DONE')):
            paused = cli.api.run(plan, state, run_id='quota')
            self.assertEqual(paused['stop_reason'], 'limit')
            self.assertIn('missing', paused['output'])
            snapshot = detach.snapshot(state, redact=True)
            self.assertEqual(snapshot['error'], 'fake quota data missing')
            self.assertIn(snapshot['error'], detach.format_status(snapshot))
            self.assertTrue(cli.api.run(plan, state)['finished'])
            self.assertNotIn('limit_reason', json.loads(state.read_text(encoding='utf-8')))

    def test_resumed_running_step_does_not_save_previous_limit(self):
        plan = dict(cwd=str(self.root), steps=[self._step('first')], max_usage=75)
        state = self.root / 'state.json'
        good = dict(provider='fake', status='ok', remaining_percent=90)

        def interrupt(run, step, row):
            row['status'] = 'RUNNING'
            run.save()
            raise KeyboardInterrupt

        with patch.object(orch.usage, 'load_and_run_usage_probes', side_effect=[[], [good]]), \
                patch.object(orch.Run, 'run_step', interrupt):
            self.assertEqual(cli.api.run(plan, state, run_id='resume')['stop_reason'], 'limit')
            with self.assertRaises(KeyboardInterrupt):
                cli.api.run(plan, state)
        saved = json.loads(state.read_text(encoding='utf-8'))
        self.assertEqual(saved['steps']['first']['status'], 'RUNNING')
        self.assertEqual(saved['stop_reason'], '')
        self.assertNotIn('limit_reason', saved)

    def test_run_checkpoint_stops_and_resumes(self):
        repo = self._git_repo()
        script = self._script('''
            emit({'kind': 'session', 'session_id': 'sess-' + tag})
            emit({'kind': 'message',
                  'text': 'ID: ' + tag + '\\nStatus: done\\nVerification: pass'})
            emit({'kind': 'completed'})
        ''')
        FakeAdapter.script = str(script)
        plan = self._plan([
            self._step('s1', checkpoint=True),
            self._step('s2'),
        ], repo, 'checkpoint_plan.json')
        state_path = self.root / 'checkpoint_state.json'
        run = orch.Run(plan, state_path, run_id='rcheck')
        code, out, err = self._capture(run.execute, out=self._out)
        self.assertEqual(code, 0, out + err)
        self.assertIn('CHECKPOINT: s1', out)
        state = json.loads(state_path.read_text(encoding='utf-8'))
        self.assertEqual(state['stop_reason'], 'checkpoint')
        self.assertFalse(state['finished'])
        self.assertEqual(state['steps']['s1']['status'], 'DONE')
        self.assertEqual(state['steps']['s2']['status'], 'pending')
        self.assertEqual(len(list((self.home / 'runs' / 'rcheck' / 'workers').iterdir())), 1)
        self.launcher.wait_idle()

        run2 = orch.Run(plan, state_path)
        code, out, err = self._capture(run2.execute, out=self._out)
        self.assertEqual(code, 0, out + err)
        self.assertIn('s1 DONE (already)', out)
        self.assertIn('ALL_DONE', out)
        state2 = json.loads(state_path.read_text(encoding='utf-8'))
        self.assertEqual(state2['stop_reason'], 'completed')
        self.assertTrue(state2['finished'])
        self.assertEqual(state2['steps']['s2']['status'], 'DONE')
        self.assertEqual(len(list((self.home / 'runs' / 'rcheck' / 'workers').iterdir())), 2)
        self.launcher.wait_idle()

    def _run_recovery_case(self, status):
        repo = self._git_repo('repo_' + status)
        run_id = 'rrec_' + status
        script = self._script('''
            with open('a.txt', 'w', encoding='utf-8') as f:
                f.write('recovered')
            emit({'kind': 'session', 'session_id': 'sess-rec'})
            time.sleep(0.4)
            emit({'kind': 'message',
                  'text': 'ID: s1\\nStatus: done\\nVerification: pass'})
            emit({'kind': 'completed'})
        ''')
        FakeAdapter.script = str(script)
        plan = self._plan([
            self._step('s1', allow=['a.txt'], require_change=True),
        ], repo, 'rec_%s_plan.json' % status)
        state_path = self.root / ('rec_%s_state.json' % status)
        run = orch.Run(plan, state_path, run_id=run_id)
        run.state['snapshots']['s1'] = orch.snapshot(cwd=repo)
        run.save()
        row = run.state['steps']['s1']
        spec = dict(provider='fake', cwd=str(repo), title='Task s1', step_id='s1',
                    mode=None, thinking=None)
        orch.dispatch(run_id, spec, '[STEP_ID: s1]\\nImplement s1', row, run.save)
        worker_id, attempt_id = row['worker_id'], row['attempt_id']
        if status == 'launching':
            row['status'] = 'launching'
            run.save()
        self.assertEqual(json.loads(state_path.read_text(encoding='utf-8'))
                         ['steps']['s1']['status'], status)

        restarted = orch.Run(plan, state_path)
        code, out, err = self._capture(restarted.execute, out=self._out)
        self.assertEqual(code, 0, out + err)
        self.assertIn('ALL_DONE', out)
        state = json.loads(state_path.read_text(encoding='utf-8'))
        final_row = state['steps']['s1']
        self.assertEqual(final_row['status'], 'DONE')
        self.assertEqual(final_row['worker_id'], worker_id)
        self.assertEqual(final_row['attempt_id'], attempt_id)
        self.assertEqual(final_row['agent_id'], worker_id)
        worker_root = self.home / 'runs' / run_id / 'workers'
        self.assertEqual(len(list(worker_root.iterdir())), 1)
        self.assertEqual(len(list((worker_root / worker_id).glob('launch-*.json'))), 1)
        self.launcher.wait_idle()

    def test_run_recovers_running_and_launching_state_without_duplicate(self):
        for status in ('RUNNING', 'launching'):
            with self.subTest(status=status):
                self._run_recovery_case(status)

    def test_recover_waits_for_launching_state_and_rejects_missing(self):
        store = rt.WorkerStore(None, 'rrecover', 'wrecover')
        row = {'worker_id': 'wrecover', 'attempt_id': 'a1', 'status': 'launching'}

        def write_later():
            time.sleep(0.15)
            atomic_write_json(store.state_path, {
                'status': rt.RUNNING, 'attempt_id': 'a1', 'session_id': None,
                'run_id': 'rrecover', 'worker_id': 'wrecover',
            })

        thread = threading.Thread(target=write_later, daemon=True)
        thread.start()
        recovered = orch.recover('rrecover', row)
        thread.join(timeout=2)
        self.assertEqual(recovered.worker_id, 'wrecover')
        self.assertTrue(store.state_path.exists())
        with self.assertRaises(ValueError):
            orch.recover('rrecover', {'worker_id': 'wmissing', 'attempt_id': 'a2',
                                      'status': rt.RUNNING})

    def test_batch_steer_continues_same_session_without_cancelling(self):
        repo = self._git_repo('repo_batch_steer')
        brief = self.root / 'batch_steer_brief.txt'
        brief.write_text('[STEP_ID: s1]\nImplement s1', encoding='utf-8')
        spec_path = self.root / 'batch_steer.json'
        spec_path.write_text(json.dumps({
            'batch_index': 1,
            'steps': [{'step_id': 's1', 'kind': 'impl', 'title': 't',
                       'provider': 'fake', 'brief_file': str(brief),
                       'cwd': str(repo), 'allow': ['a.txt']}],
        }), encoding='utf-8')
        state_path = self.root / 'batch_steer_state.json'
        flow = self.root / 'batch-steer-flow.jsonl'
        FakeAdapter.script = str(self._script('''
            from pathlib import Path
            root = Path(__file__).parent
            emit({'kind': 'session', 'session_id': resume or 'sess-bs'})
            if not resume:
                (root / 'bs_started').write_text('1')
                while not (root / 'bs_go').exists():
                    time.sleep(0.02)
            Path('a.txt').write_text('batch')
            emit({'kind': 'message',
                  'text': 'ID: s1\\nStatus: done\\nVerification: pass'})
            emit({'kind': 'completed'})
        ''', log=flow))
        args = Namespace(run_id='rbsteer', spec=spec_path, state=state_path, timeout=10)
        result = {}

        def target():
            result['code'], result['out'], result['err'] = self._capture(
                orch.cmd_run_batch, args)

        thread = threading.Thread(target=target)
        thread.start()
        steered = {}
        try:
            deadline = time.monotonic() + 10
            while time.monotonic() < deadline:
                if (self.root / 'bs_started').exists():
                    saved = json.loads(state_path.read_text(encoding='utf-8'))
                    worker = saved['steps']['s1'].get('worker_id')
                    if worker and rt.WorkerStore(None, saved['run_id'], worker).read_state().get('session_id'):
                        break
                time.sleep(0.02)
            else:
                self.fail('batch worker did not start')
            steer_thread = threading.Thread(target=lambda: steered.update(
                item=steer.request_steer(state_path, 'NEW DIRECTION', 's1')))
            steer_thread.start()
            time.sleep(0.2)
            (self.root / 'bs_go').write_text('1')
            steer_thread.join(timeout=10)
            self.assertFalse(steer_thread.is_alive())
        finally:
            (self.root / 'bs_go').write_text('1')
            thread.join(timeout=15)
            self.assertFalse(thread.is_alive(), 'batch did not finish')
            self.launcher.wait_idle()
        self.assertEqual(result['code'], 0, result.get('out', '') + result.get('err', ''))
        self.assertEqual(steered['item']['delivery'], 'delivered')
        entries = self._flow_entries(flow)
        self.assertEqual(len(entries), 2)
        self.assertIsNone(entries[0]['resume'])
        self.assertEqual(entries[1]['resume'], 'sess-bs')
        self.assertIn('NEW DIRECTION', entries[1]['prompt'])
        saved = json.loads(state_path.read_text(encoding='utf-8'))
        self.assertEqual(saved['steps']['s1']['status'], 'DONE')

    def test_batch_recovers_existing_worker_without_duplicate(self):
        repo = self._git_repo('repo_batch')
        brief = self.root / 'batch_brief_rec.txt'
        brief.write_text('[STEP_ID: s1]\\nImplement s1', encoding='utf-8')
        spec_path = self.root / 'batch_rec.json'
        spec_path.write_text(json.dumps({
            'batch_index': 1,
            'steps': [{'step_id': 's1', 'kind': 'impl', 'title': 't',
                       'provider': 'fake', 'brief_file': str(brief),
                       'cwd': str(repo), 'allow': ['a.txt']}],
        }), encoding='utf-8')
        state_path = self.root / 'batch_rec_state.json'
        args = Namespace(run_id='rbatch', spec=spec_path, state=state_path, timeout=5)
        script = self._script('''
            with open('a.txt', 'w', encoding='utf-8') as f:
                f.write('batch')
            emit({'kind': 'session', 'session_id': 'sess-batch'})
            time.sleep(0.4)
            emit({'kind': 'message',
                  'text': 'ID: s1\\nStatus: done\\nVerification: pass'})
            emit({'kind': 'completed'})
        ''')
        FakeAdapter.script = str(script)
        batch = orch.Batch(args)
        cwd = batch.config['s1']['cwd']
        batch.state['cwd_snapshots'][cwd] = orch.snapshot(cwd=cwd)
        batch.save()
        row = batch.steps['s1']
        orch.dispatch(batch.run_id, batch.config['s1'],
                      batch.config['s1']['brief_file'].read_text(encoding='utf-8'),
                      row, batch.save)
        worker_id, attempt_id = row['worker_id'], row['attempt_id']

        restarted = orch.Batch(args)
        self.assertEqual(restarted.steps['s1']['status'], 'RUNNING')
        restarted.dispatch()
        self.assertEqual(restarted.steps['s1']['agent_id'], worker_id)
        code, out, err = self._capture(restarted.wait, 5, out=self._out)
        self.assertEqual(code, 0, out + err)
        self.assertIn('s1 DONE', out)
        final_row = restarted.steps['s1']
        self.assertEqual(final_row['worker_id'], worker_id)
        self.assertEqual(final_row['attempt_id'], attempt_id)
        self.assertEqual(final_row['agent_id'], worker_id)
        self.assertEqual(final_row['check_rc'], 0)
        self.assertEqual(final_row['changed'], ['a.txt'])
        worker_root = self.home / 'runs' / 'rbatch' / 'workers'
        self.assertEqual(len(list(worker_root.iterdir())), 1)
        self.assertEqual(len(list((worker_root / worker_id).glob('launch-*.json'))), 1)
        self.launcher.wait_idle()


class VerifyCommandFlowTests(OrchestrationTestBase):
    REPLY = 'ID: s1\nStatus: done\nVerification: skipped'

    def test_skipped_needs_engine_verification(self):
        self.assertFalse(orch.matches_expected(self.REPLY, 's1', 'impl')[0])
        self.assertTrue(orch.matches_expected(self.REPLY, 's1', 'impl', allow_skipped=True)[0])
        failed = self.REPLY.replace('skipped', 'fail')
        self.assertFalse(orch.matches_expected(failed, 's1', 'impl', allow_skipped=True)[0])

    def test_run_accepts_skipped_only_with_verify_cmd(self):
        script = self._script("emit({'kind': 'message', 'text': %r})\n" % self.REPLY)
        FakeAdapter.script = str(script)
        repo = self._git_repo()
        for name, extra, status in (('with', {'verify_cmd': [sys.executable, '-c', 'pass']}, 'DONE'),
                                    ('without', {}, 'FAILED')):
            plan = self._plan([self._step('s1', **extra)], repo, name + '.json')
            state = self.root / (name + '_state.json')
            self._capture(orch.Run(plan, state, 'r' + name).execute, out=self._out)
            row = json.loads(state.read_text(encoding='utf-8'))['steps']['s1']
            self.assertEqual(row['status'], status, row)

    def test_passed_verification_is_not_rerun_on_resume(self):
        step = self._step('s1', verify_cmd=['check'])
        plan = self._plan([step], self.root)
        run = orch.Run(plan, self.root / 'state.json', 'rverify')
        step = run.steps[0]
        row = run.state['steps']['s1']
        with patch.object(orch, 'run_verify', return_value=(0, '')) as verify:
            run.verify_step(step, row)
            resumed = orch.Run(plan, self.root / 'state.json')
            resumed.verify_step(resumed.steps[0], resumed.state['steps']['s1'])
            self.assertEqual(verify.call_count, 1)
            resumed.verify_step(resumed.steps[0], dict(row, phase='fix'))
            self.assertEqual(verify.call_count, 2)

    def test_pi_short_context_uses_last_turn(self):
        self.assertTrue(orch._short_context(
            dict(input_tokens=90000, output_tokens=9, usage=dict(totalTokens=500)), 'pi'))
        self.assertTrue(orch._short_context(
            dict(input_tokens=90000, output_tokens=9, usage=dict(input=5, cacheRead=6)), 'pi'))
        self.assertFalse(orch._short_context(
            dict(input_tokens=5, output_tokens=9, usage=dict(totalTokens=50000)), 'pi'))


if __name__ == '__main__':
    unittest.main()
