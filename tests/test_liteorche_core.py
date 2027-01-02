import json
import os
from pathlib import Path
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'skills' / 'orche-lite' / 'scripts'))
from liteorche.platform_compat import acquire_lock, atomic_write_json, is_locked, terminate_process_tree
from liteorche.platform_compat import resolve_safe_executable
from liteorche import git_checks
from liteorche.profiles import ProfileError
from liteorche.providers.base import Capabilities, Event, ProviderAdapter
from liteorche.runtime import (COMPLETED, CRASHED, RUNNING, STARTING, TERMINAL_STATES,
                               RETRY_WITH_APPROVAL, WAITING_INPUT, WAITING_PERMISSION,
                               WorkerStore, prepare_launch, runtime_root)


class CoreTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.store = WorkerStore(self.root, 'run-1', 'worker-1')

    def test_safe_executable_search(self):
        previous = os.getcwd()
        self.addCleanup(os.chdir, previous)
        os.chdir(self.root)
        name = 'fake.exe'
        local = self.root / name
        safe = self.root / 'bin' / name
        safe.parent.mkdir()
        for path in (local, safe):
            path.touch(mode=0o755)
        unsafe = os.pathsep.join(['', '.', 'bin', str(self.root)])
        with patch.dict(os.environ, PATH=unsafe):
            with self.assertRaises(FileNotFoundError):
                resolve_safe_executable(name)
            for arg in ('.', './' + name, 'bin/' + name):
                with self.assertRaises(ValueError):
                    resolve_safe_executable(arg)
            self.assertEqual(resolve_safe_executable(str(local)), str(local))
            os.environ['PATH'] += os.pathsep + str(safe.parent)
            self.assertEqual(resolve_safe_executable(name), str(safe))
        target = self.root / 'target'
        target.mkdir()
        target_bin = target / name
        target_bin.touch(mode=0o755)
        with patch.dict(os.environ, PATH=str(target)):
            self.assertEqual(resolve_safe_executable(name), str(target_bin))
            with self.assertRaises(FileNotFoundError):
                resolve_safe_executable(name, cwd=target)
            with self.assertRaises(FileNotFoundError):
                resolve_safe_executable(name, cwd=str(target))
            self.assertEqual(resolve_safe_executable(name, cwd=self.root), str(target_bin))
            with self.assertRaises(FileNotFoundError):
                from liteorche.platform_compat import run_process_group
                run_process_group([name], cwd=str(target), timeout=5)

    def test_windows_curdir_match_does_not_shadow_safe_executable(self):
        self.addCleanup(os.chdir, os.getcwd())
        os.chdir(self.root)
        safe = self.root / 'bin'
        safe.mkdir()
        for folder in (self.root, safe):
            (folder / 'fake.exe').touch(mode=0o755)
        with patch.object(sys, 'platform', 'win32'), \
                patch.dict(os.environ, PATH=str(safe), PATHEXT='.cmd;.exe'), \
                patch('liteorche.platform_compat.shutil.which',
                      return_value=os.path.join(os.curdir, 'fake.exe')):
            for name in ('fake.exe', 'fake'):
                self.assertEqual(resolve_safe_executable(name), str(safe / 'fake.exe'))

    def test_safe_executable_searches_each_folder_and_rejects_curdir(self):
        folder_one = self.root / 'first'
        folder_two = self.root / 'second'
        folder_one.mkdir()
        folder_two.mkdir()
        target = folder_two / 'codex.exe'
        with patch.dict(os.environ, PATH=os.pathsep.join([str(folder_one), str(folder_two)])):
            calls = []

            def fake_which(name, path=None):
                calls.append((name, path))
                return str(target) if path == str(folder_two) else None

            with patch('liteorche.platform_compat.shutil.which', side_effect=fake_which):
                self.assertEqual(resolve_safe_executable('codex'), str(target))
            self.assertEqual(calls, [('codex', str(folder_one)), ('codex', str(folder_two))])

            # Windows shutil.which may fall back to os.curdir; reject that result.
            with patch('liteorche.platform_compat.shutil.which',
                       return_value=os.path.join(os.getcwd(), 'codex.exe')):
                with self.assertRaises(FileNotFoundError):
                    resolve_safe_executable('codex')
            cwd_target = self.root / 'target'
            cwd_target.mkdir()
            with patch('liteorche.platform_compat.shutil.which',
                       return_value=str(cwd_target / 'codex.exe')):
                with self.assertRaises(FileNotFoundError):
                    resolve_safe_executable('codex', cwd=cwd_target)

    def test_git_checks_uses_resolved_safe_git(self):
        completed = subprocess.CompletedProcess([], 0, stdout='', stderr='')
        with patch('liteorche.git_checks.resolve_safe_executable',
                   return_value='/safe/bin/git') as resolve, \
             patch('liteorche.git_checks.subprocess.run', return_value=completed) as run:
            git_checks.git('status')
        resolve.assert_called_once_with('git', cwd=os.getcwd())
        self.assertEqual(run.call_args[0][0][0], '/safe/bin/git')

    def test_run_process_group_cleans_up_on_keyboard_interrupt(self):
        class FakeProc:
            pid = 4242

            def __init__(self):
                self.killed = False

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

            def communicate(self, timeout=None):
                raise KeyboardInterrupt()

            def poll(self):
                return None if not self.killed else -9

            def kill(self):
                self.killed = True

        proc = FakeProc()
        with patch('liteorche.platform_compat.subprocess.Popen', return_value=proc), \
             patch('liteorche.platform_compat.terminate_process_tree') as terminate:
            with self.assertRaises(KeyboardInterrupt):
                from liteorche.platform_compat import run_process_group
                run_process_group('echo', cwd=str(self.root), timeout=5)
        terminate.assert_called_once_with(proc.pid)
        self.assertTrue(proc.killed)

    def test_claude_read_only_rejects_scope_overrides(self):
        spec = dict(provider='claude', cwd=str(self.root), read_only=True)
        for flag in ('--settings', '--add-dir', '--tools',
                     '--allow-dangerously-skip-permissions', '--setting-sources',
                     '--plugin-dir'):
            for args in ([flag, 'other'], [flag + '=other']):
                profile = dict(provider='claude', executable=sys.executable, args=args)
                for session in (None, 'previous'):
                    with self.subTest(args=args, session=session), self.assertRaisesRegex(
                            ProfileError, 'Unsafe profile argument'):
                        prepare_launch(self.store, 'a', 'task', spec, session, profile=profile)

    def test_codex_read_only_rejects_approval_overrides(self):
        spec = dict(provider='codex', cwd=str(self.root), read_only=True)
        for args in (['-a', 'never'], ['--ask-for-approval', 'never'],
                     ['-a=never'], ['-anever'], ['--ask-for-approval=never']):
            profile = dict(provider='codex', executable=sys.executable, args=args)
            for session in (None, 'previous'):
                with self.subTest(args=args, session=session), self.assertRaisesRegex(
                        ProfileError, 'Unsafe profile argument'):
                    prepare_launch(self.store, 'a', 'task', spec, session, profile=profile)

    def test_read_only_launch_and_resume(self):
        for provider in ('claude', 'pi', 'codex', 'gemini', 'agy'):
            spec = dict(provider=provider, cwd=str(self.root), read_only=True)
            args = (['--sandbox', 'workspace-write'] if provider == 'codex' else
                    ['--tools', 'write'] if provider == 'pi' else [] if provider == 'agy' else ['--verbose'])
            profile = dict(provider=provider, executable=sys.executable, args=args)
            for session in (None, 'previous'):
                with self.subTest(provider=provider, session=session):
                    if provider == 'gemini':
                        with self.assertRaisesRegex(ProfileError, 'read-only'):
                            prepare_launch(self.store, 'a', 'task', spec, session, profile=profile)
                        continue
                    data = prepare_launch(self.store, 'a', 'task', spec, session, profile=profile)
                    self.assertTrue(data['spec']['read_only'])
                    self.assertFalse(data['live_permission'])
                    if provider == 'agy':
                        index = data['cmd'].index('--mode')
                        self.assertEqual(data['cmd'][index + 1], 'plan')
                        continue
                    flags = {'claude': ['--tools', 'Read,Grep,Glob', '--strict-mcp-config',
                                        '--permission-prompts', 'none'],
                             'pi': ['--no-mcp', '--tools', 'read,grep,find,ls'],
                             'codex': (['-c', 'sandbox_mode=read-only', '-'] if session else
                                       ['--sandbox', 'read-only', '-'])}[provider]
                    expected_args = [] if provider == 'codex' else args
                    self.assertEqual(data['cmd'][-len(flags)-len(expected_args):], expected_args + flags)
                    if provider == 'codex':
                        self.assertNotIn('workspace-write', data['cmd'])
                        if session:
                            self.assertNotIn('--sandbox', data['cmd'])
                            self.assertNotIn('-s', data['cmd'])
                        else:
                            self.assertEqual(data['cmd'].count('--sandbox'), 1)
                    self.assertNotIn('host', data['cmd'])
            with self.assertRaises(ProfileError):
                prepare_launch(self.store, 'a', 'task', spec, profile=dict(profile, args=['--']))
        for codex_args in (['-s', 'workspace-write'], ['--sandbox=danger-full-access'],
                           ['-s=workspace-write', '--model', 'm'],
                           ['-sworkspace-write', '--model', 'm']):
            codex_spec = dict(provider='codex', cwd=str(self.root), read_only=True)
            codex_profile = dict(provider='codex', executable=sys.executable, args=codex_args)
            for session in (None, 'previous'):
                with self.subTest(codex_args=codex_args, session=session):
                    data = prepare_launch(self.store, 'a', 'task', codex_spec, session, profile=codex_profile)
                    flags = ['-c', 'sandbox_mode=read-only', '-'] if session else ['--sandbox', 'read-only', '-']
                    self.assertEqual(data['cmd'][-len(flags):], flags)
                    self.assertFalse(any(a in ('-s', 'workspace-write', '--sandbox=danger-full-access',
                                               '-s=workspace-write', '-sworkspace-write')
                                         for a in data['cmd']))
                    self.assertEqual(data['cmd'].count('--sandbox'), 0 if session else 1)
        with self.assertRaises(ValueError):
            prepare_launch(self.store, 'a', 'task', dict(provider='pi', cwd=str(self.root)),
                           profile=dict(provider='pi', executable='./pi'))

    def test_guide_documents_init_doctor_and_read_only_providers(self):
        guide = (Path(__file__).resolve().parents[1] / 'docs' / 'guide.md').read_text(encoding='utf-8')
        helper = guide.split('## Helper Commands', 1)[1].split('###', 1)[0]
        self.assertIn('`init`', helper)
        self.assertIn('`doctor`', helper)
        provider = guide.split('## Provider Support', 1)[1].split('## Quick Setup', 1)[0]
        for name in ('claude', 'codex', 'pi', 'agy'):
            self.assertIn('`' + name + '`', provider)
        self.assertIn('`gemini` cannot enforce read-only mode', provider)
        self.assertIn('your own `agy` allow rules can still apply', provider)
        self.assertNotIn('`pi` has no interactive permission approval', provider)

    def test_lock(self):
        path = self.store.lock_path
        with acquire_lock(path) as handle:
            identity = path.stat()
            self.assertFalse(os.get_inheritable(handle.fileno()))
            self.assertTrue(is_locked(path))
            with self.assertRaises(BlockingIOError):
                acquire_lock(path)
        self.assertFalse(is_locked(path))
        with acquire_lock(path, blocking=True):
            self.assertTrue(os.path.samestat(identity, path.stat()))

    def test_atomic_write(self):
        path = self.root / 'nested' / 'data.json'
        atomic_write_json(path, {'old': True})
        atomic_write_json(path, {'new': '한글'})
        with self.assertRaises(TypeError):
            atomic_write_json(path, {'invalid': object()})
        self.assertEqual(json.loads(path.read_text(encoding='utf-8')), {'new': '한글'})
        self.assertEqual(list(path.parent.iterdir()), [path])

    def test_root_and_ids(self):
        with patch.dict(os.environ, LITEORCHE_HOME=str(self.root)):
            self.assertEqual(runtime_root(), self.root)
            self.assertEqual(runtime_root(self.root / 'other'), self.root / 'other')
        with self.assertRaises(ValueError):
            WorkerStore(self.root, '..', 'worker')
        self.store.write_state(dict(status=STARTING, session_id='s', attempt_id='a'))
        self.assertEqual(self.store.read_state(), dict(status=STARTING, run_id='run-1',
                         worker_id='worker-1', session_id='s', attempt_id='a'))

    def test_liveness(self):
        store = self.store
        self.assertIsNone(store.check_liveness())
        with acquire_lock(store.lock_path):
            store.write_state(dict(status=RUNNING))
            self.assertEqual(store.check_liveness(), RUNNING)
        self.assertEqual(store.check_liveness(), CRASHED)
        self.assertEqual(store.read_state()['status'], RUNNING)
        for status in TERMINAL_STATES | {WAITING_INPUT, RETRY_WITH_APPROVAL}:
            store.write_state(dict(status=status))
            self.assertEqual(store.check_liveness(), status)

    def test_terminal_updates_are_ignored(self):
        for status in TERMINAL_STATES:
            self.store.write_state(dict(status=status, attempt_id='a'))
            before = self.store.read_state()
            def late_update(current):
                self.assertTrue(is_locked(self.store.worker_dir / 'state.lock'))
                return dict(current, status=RUNNING)
            self.assertEqual(self.store.update_state(late_update), before)
            self.assertEqual(self.store.read_state(), before)

    def test_events(self):
        store = self.store
        self.assertEqual(store.read_events(), [])
        events = [{'type': 'MESSAGE', 'data': {'text': 'one\ntwo'}}, {'type': COMPLETED}]
        for event in events:
            store.append_event(event)
        self.assertEqual(store.read_events(), events)
        self.assertEqual(store.read_events(tail=1), events[-1:])
        self.assertEqual(store.read_events(tail=0), [])

    def test_append_after_partial_event(self):
        store = self.store
        store.events_path.write_bytes(b'{"n":1}\n{"n":')
        store.append_event({'n': 2})
        self.assertEqual(store.read_events(), [{'n': 1}, {'n': 2}])
        self.assertEqual(store.read_events(tail=2), store.read_events())

    def test_terminate_exited_process(self):
        if os.name == 'nt':
            error = subprocess.CalledProcessError(128, 'taskkill')
            with patch('liteorche.platform_compat.resolve_safe_executable',
                       return_value='/safe/taskkill'), \
                 patch('subprocess.run', side_effect=error):
                terminate_process_tree(123)
        else:
            with patch('os.killpg', side_effect=ProcessLookupError):
                terminate_process_tree(123)

    @patch('os.name', 'nt')
    def test_taskkill_errors(self):
        for code in (128, 5):
            error = subprocess.CalledProcessError(code, 'taskkill')
            with patch('liteorche.platform_compat.resolve_safe_executable',
                       return_value='/safe/taskkill') as resolve, \
                 patch('liteorche.platform_compat.subprocess.run',
                       side_effect=error) as run:
                if code == 128:
                    terminate_process_tree(123)
                else:
                    with self.assertRaises(subprocess.CalledProcessError):
                        terminate_process_tree(123)
                resolve.assert_called_once_with('taskkill')
                self.assertEqual(run.call_args.args[0],
                                 ['/safe/taskkill', '/PID', '123', '/T', '/F'])
                self.assertEqual(run.call_args.kwargs.get('stdout'), subprocess.DEVNULL)
                self.assertEqual(run.call_args.kwargs.get('stderr'), subprocess.DEVNULL)

    @patch('os.name', 'nt')
    def test_taskkill_missing_or_oserror_is_skipped(self):
        with patch('liteorche.platform_compat.resolve_safe_executable',
                   side_effect=FileNotFoundError('taskkill')), \
             patch('liteorche.platform_compat.subprocess.run') as run:
            terminate_process_tree(123)
        run.assert_not_called()
        with patch('liteorche.platform_compat.resolve_safe_executable',
                   return_value='/safe/taskkill'), \
             patch('liteorche.platform_compat.subprocess.run',
                   side_effect=PermissionError('denied')) as run:
            terminate_process_tree(123)
        run.assert_called_once()

    def test_run_process_group_preserves_timeout_when_cleanup_raises_oserror(self):
        class FakeProc:
            pid = 4242

            def __init__(self):
                self.killed = False

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

            def communicate(self, timeout=None):
                raise subprocess.TimeoutExpired('cmd', timeout)

            def poll(self):
                return None if not self.killed else -9

            def kill(self):
                self.killed = True

        proc = FakeProc()
        from liteorche.platform_compat import run_process_group
        with patch('liteorche.platform_compat.subprocess.Popen', return_value=proc), \
             patch('liteorche.platform_compat.terminate_process_tree',
                   side_effect=PermissionError('denied')):
            with self.assertRaises(subprocess.TimeoutExpired):
                run_process_group('cmd', cwd=str(self.root), timeout=5)
        self.assertTrue(proc.killed)

    @unittest.skipIf(os.name == 'nt', 'Requires POSIX process groups')
    @patch('liteorche.platform_compat.sys.platform', 'darwin')
    def test_darwin_ps_oserror_preserves_permission_error(self):
        with patch('os.killpg', side_effect=PermissionError()), \
             patch('os.kill', return_value=None), \
             patch('liteorche.platform_compat.subprocess.run',
                   side_effect=PermissionError('ps denied')):
            with self.assertRaises(PermissionError):
                terminate_process_tree(123)

    def test_run_process_group_preserves_keyboard_interrupt_when_cleanup_raises_oserror(self):
        class FakeProc:
            pid = 4242

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

            def communicate(self, timeout=None):
                raise KeyboardInterrupt()

            def poll(self):
                return None

            def kill(self):
                pass

        from liteorche.platform_compat import run_process_group
        with patch('liteorche.platform_compat.subprocess.Popen', return_value=FakeProc()), \
             patch('liteorche.platform_compat.terminate_process_tree',
                   side_effect=OSError('cleanup failed')):
            with self.assertRaises(KeyboardInterrupt):
                run_process_group('cmd', cwd=str(self.root), timeout=5)

    @unittest.skipIf(os.name == 'nt', 'Requires POSIX process groups')
    def test_terminate_detached_child(self):
        proc = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'],
                                start_new_session=True)
        try:
            terminate_process_tree(proc.pid)
            self.assertLess(proc.wait(timeout=5), 0)
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.wait()

    @unittest.skipIf(os.name == 'nt', 'Requires POSIX process groups')
    def test_run_process_group_kills_background_child_after_parent_exit(self):
        from liteorche.platform_compat import run_process_group
        pid_file = self.root / 'child.pid'
        cmd = 'sleep 60 & echo $! > "{}"; exit 0'.format(pid_file)
        with self.assertRaises(subprocess.TimeoutExpired):
            run_process_group(cmd, cwd=str(self.root), timeout=2)
        child = int(pid_file.read_text().strip())
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            try:
                os.kill(child, 0)
            except ProcessLookupError:
                return
            time.sleep(0.05)
        os.kill(child, signal.SIGKILL)
        self.fail('Background child survived process group cleanup')

    def test_stale_permission_response(self):
        store = self.store
        for attempt in ('a', 'b'):
            store.write_state(dict(status=WAITING_PERMISSION, attempt_id=attempt))
            store.write_permission_request('0', {})
        with self.assertRaises(ValueError):
            store.write_permission_response('0', 'allow', attempt_id='a')
        self.assertIsNone(store.consume_permission_response('0'))
        store.write_permission_response('0', 'deny', attempt_id='b')
        self.assertEqual(store.consume_permission_response('0')['decision'], 'deny')

    def test_permission_per_attempt(self):
        store = self.store
        for attempt, decision in [('a', 'allow'), ('b', 'deny')]:
            store.write_state(dict(status=WAITING_PERMISSION, attempt_id=attempt))
            self.assertIsNone(store.consume_permission_response('0'))
            store.write_permission_request('0', {})
            store.write_permission_response('0', decision, attempt_id=attempt)
            with self.assertRaises(FileExistsError):
                store.write_permission_request('0', {})
        self.assertEqual(store.consume_permission_response('0')['decision'], 'deny')
        store.write_state(dict(status=WAITING_PERMISSION, attempt_id='a'))
        self.assertEqual(store.consume_permission_response('0')['decision'], 'allow')

    def test_permission_once(self):
        store = self.store
        store.write_permission_request('q1', {'tool': 'read'})
        self.assertIsNone(store.consume_permission_response('q1'))
        store.write_permission_response('q1', 'allow', attempt_id=None)
        path = store.control_dir / 'perm-q1.res.json'
        record = json.loads(path.read_text(encoding='utf-8'))
        self.assertEqual(store.consume_permission_response('q1')['decision'], 'allow')
        self.assertFalse(path.exists())
        atomic_write_json(path, record)
        self.assertIsNone(store.consume_permission_response('q1'))
        with self.assertRaises(FileExistsError):
            store.write_permission_response('q1', 'allow', attempt_id=None)
        with self.assertRaises(FileExistsError):
            store.write_permission_request('q1', {})

    def test_permission_binding(self):
        store = self.store
        store.write_state(dict(status=WAITING_PERMISSION, attempt_id='a'))
        store.write_permission_request('q1', {})
        store.write_permission_response('q1', 'deny', attempt_id='a')
        path = store.control_dir / 'a' / 'perm-q1.res.json'
        original = json.loads(path.read_text(encoding='utf-8'))
        for key in ('run_id', 'worker_id', 'req_id'):
            with self.subTest(key=key):
                atomic_write_json(path, {**original, key: 'wrong'})
                with self.assertRaises(ValueError):
                    store.consume_permission_response('q1')
        atomic_write_json(path, original)
        store.write_state(dict(status=WAITING_PERMISSION, attempt_id='b'))
        store.write_permission_request('q1', {})
        atomic_write_json(store.control_dir / 'b' / path.name, original)
        with self.assertRaises(ValueError):
            store.consume_permission_response('q1')

    def test_adapter_contract(self):
        caps = Capabilities(supports_resume=True, approval_scope='sandbox')
        self.assertTrue(caps.supports_resume)
        self.assertFalse(caps.supports_live_permission)
        with self.assertRaises(ValueError):
            Capabilities(approval_scope='all')
        with self.assertRaises(TypeError):
            Capabilities(supports_resume='yes')
        self.assertTrue(Event('MESSAGE', {'text': 'hello'}).ts)
        with self.assertRaises(ValueError):
            Event('OTHER')
        with self.assertRaises(TypeError):
            Event('MESSAGE', [])
        with self.assertRaises(TypeError):
            ProviderAdapter()

    def test_preflight_environment_offline_warnings(self):
        from liteorche.runtime import preflight_environment

        with patch('subprocess.Popen', side_effect=AssertionError), \
                patch('liteorche.runtime._path_writable', return_value=True):
            if sys.platform == 'darwin':
                with patch('liteorche.watch._mac_start_time', return_value=object()):
                    self.assertEqual(preflight_environment({'pi': {'provider': 'pi'}},
                                                           home=self.root), [])
                with patch('liteorche.watch._mac_start_time', return_value=None):
                    warnings = preflight_environment(home=self.root)
                    self.assertEqual(len(warnings), 1)
                    self.assertIn('libproc', warnings[0])

        pi_dir = self.root / 'pi-agent'
        with patch('subprocess.Popen', side_effect=AssertionError), \
                patch.dict(os.environ, {'PI_CODING_AGENT_DIR': str(pi_dir)}), \
                patch('liteorche.runtime._path_writable',
                      side_effect=lambda p: str(p) != str(pi_dir)):
            if sys.platform == 'darwin':
                with patch('liteorche.watch._mac_start_time', return_value=object()):
                    warnings = preflight_environment({'my-pi': {'provider': 'pi'}},
                                                     home=self.root)
            else:
                warnings = preflight_environment({'my-pi': {'provider': 'pi'}},
                                                 home=self.root)
        self.assertTrue(any('Pi agent directory is not writable' in w for w in warnings))
        self.assertTrue(any(str(pi_dir) in w for w in warnings))

    def test_watch_expired_waiting_does_not_keep_old_failed_visible(self):
        import datetime
        from liteorche import watch as watch_mod
        from liteorche.runtime import FAILED

        now = datetime.datetime(2026, 12, 29, 12, 0, 0, tzinfo=datetime.timezone.utc)
        started = now - datetime.timedelta(minutes=1)
        expired = (now - datetime.timedelta(seconds=watch_mod.WAITING_EXPIRE_SECONDS + 10)).isoformat()

        waiting = WorkerStore(self.root, 'run-old', 'w-wait')
        waiting.write_state({'status': RETRY_WITH_APPROVAL, 'ended_at': expired})
        failed = WorkerStore(self.root, 'run-old', 'w-fail')
        failed.write_state({'status': FAILED, 'ended_at': expired})

        rows = watch_mod.collect(self.root, started, now)
        self.assertEqual(rows, [])


if __name__ == '__main__':
    unittest.main()
