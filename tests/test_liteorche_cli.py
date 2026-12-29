"""Exercise the standalone CLI without launching providers or Git."""

from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch

SCRIPTS = Path(__file__).resolve().parents[1] / 'skills' / 'orche-lite' / 'scripts'
sys.path.insert(0, str(SCRIPTS))
try:
    from liteorche import cli
finally:
    sys.path.pop(0)


class CliTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.file = self.root / 'input.txt'
        self.file.write_text('first\nsecond\n', encoding='utf-8')
        self.state = self.root / 'state.json'
        self.run_args = ['run', '--plan', self.file, '--state', self.state]
        self.batch_args = ['run-batch', '--spec', self.file, '--run-id', 'r',
                           '--state', self.state]
        self.mock(cli.rt, 'runtime_root', return_value=self.root)
        self.mock(cli.engine, 'file_lock')

    def mock(self, module, name, **kwargs):
        target = patch.object(module, name, **kwargs)
        self.addCleanup(target.stop)
        return target.start()

    def invoke(self, *args, code=0):
        out, err = StringIO(), StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            try:
                result = cli.main(list(map(str, args)))
            except SystemExit as exc:
                result = exc.code
        self.assertEqual(result, code, err.getvalue())
        self.error = err.getvalue()
        return out.getvalue()

    def test_status_overview_and_positional_state(self):
        self.assertEqual(self.invoke('status'), 'STATUS: idle (no active or recent runs)\n')
        detach = cli.detach
        detach.atomic_write_json(self.state, {'steps': {'s': {'status': 'DONE'}}})
        detach.atomic_write_json(detach.record_path(self.state),
                                 {'status': 'completed', 'command': 'run'})
        detach._remember_state(self.state)
        detach._remember_state(self.root / 'gone.json')
        self.assertIn(f'STATUS: completed | run | 1/1 | {self.state}', self.invoke('status'))
        self.assertIn('s DONE', self.invoke('status', self.state, '-w', '0'))

    def test_successful_detach_is_indexed_and_points_to_orche(self):
        detach = cli.detach
        self.mock(detach, '_validate')

        def start_child(command, **kwargs):
            job = json.loads(command[-1])
            path = Path(job['args']['state'])
            detach.atomic_write_json(detach.record_path(path),
                                     {'launch_id': job['launch_id'], 'command': job['command'],
                                      'status': 'completed'})
            return Mock(poll=Mock(return_value=0))

        self.mock(detach, 'detached_popen', side_effect=start_child)
        with patch.object(sys, 'argv', ['orche']):
            text = self.invoke('parallel', self.file, self.state, '-d')
        self.assertIn('CHECK: orche status', text)
        self.assertEqual(detach.recent_states(), [self.state.resolve()])
        self.assertIn('STATUS: completed | run-parallel', self.invoke('status'))

    def test_recent_detached_states_are_bounded_and_deduplicated(self):
        paths = [self.root / f'state-{i}.json' for i in range(11)]
        for path in paths + [paths[2]]:
            cli.detach._remember_state(path)
        self.assertEqual(cli.detach.recent_states(), [paths[2], *paths[:2:-1], paths[1]])
        with patch.object(cli.detach, 'atomic_write_json', side_effect=OSError('disk')):
            cli.detach._remember_state(paths[0])
        self.assertNotIn(paths[0], cli.detach.recent_states())

    def test_positional_batch_uses_temp_state_and_normalizes_detach(self):
        with patch.object(cli.tempfile, 'gettempdir', return_value=str(self.root.resolve())):
            batch = self.mock(cli.engine, 'cmd_run_batch', return_value=0)
            text = self.invoke('batch', self.file)
            args = batch.call_args.args[0]
            self.assertEqual((args.cmd, args.spec, args.state.parent),
                             ('run-batch', self.file, self.root.resolve()))
            self.assertIn(f'STATE: {args.state}', text)
            self.assertRegex(args.run_id, r'^r\d{14}-[0-9a-f]{4}$')
            self.assertFalse(args.state.exists())
            cli.detach.atomic_write_json(self.state, {'run_id': 'prior'})
            self.invoke('batch', self.file, self.state)
            self.assertEqual(batch.call_args.args[0].run_id, 'prior')
            start = self.mock(cli.detach, 'cmd_detach', return_value=0)
            self.invoke('batch', self.file, '-d')
            self.assertEqual(start.call_args.args[0].cmd, 'run-batch')
            self.assertEqual(batch.call_count, 2)

    def test_send_accepts_inline_or_file(self):
        send = self.mock(cli.engine, 'send')
        for argv, message in ((('hello',), 'hello'), (('-m', 'hello'), 'hello'),
                              (('--brief-file', self.file), 'first\nsecond\n')):
            with self.subTest(argv=argv):
                self.invoke('send', 'w', *argv)
                send.assert_called_with('w', message)
        self.invoke('send', 'w', 'one', '-m', 'two', code=2)
        self.invoke('send', 'w', 'hello', '--brief-file', self.file, code=2)

    def test_module_entry(self):
        for arg in ('--help', 'run-id'):
            with self.subTest(arg=arg):
                proc = subprocess.run(
                    [sys.executable, '-m', 'liteorche', arg], cwd=self.root,
                    env=dict(os.environ, PYTHONPATH=str(SCRIPTS)),
                    capture_output=True, text=True, timeout=15)
                self.assertEqual(proc.returncode, 0, proc.stderr)
                if arg == '--help':
                    self.assertIn('Standalone Orche-lite coordinator.', proc.stdout)
                    self.assertIn('run-batch', proc.stdout)
                else:
                    self.assertRegex(proc.stdout.strip(), r'^r\d{14}-[0-9a-f]{4}$')

    def test_helper_script_entry(self):
        helper = SCRIPTS / 'orche_helper.py'
        env = {key: value for key, value in os.environ.items() if key != 'PYTHONPATH'}
        for arg in ('--help', 'run-id'):
            with self.subTest(arg=arg):
                proc = subprocess.run(
                    [sys.executable, str(helper), arg], cwd=self.root,
                    env=env, capture_output=True, text=True, timeout=15)
                self.assertEqual(proc.returncode, 0, proc.stderr)
                if arg == '--help':
                    self.assertIn('Standalone Orche-lite coordinator.', proc.stdout)
                    self.assertIn('run-batch', proc.stdout)
                else:
                    self.assertRegex(proc.stdout.strip(), r'^r\d{14}-[0-9a-f]{4}$')

    def onboarding(self):
        previous = Path.cwd()
        self.addCleanup(os.chdir, previous)
        os.chdir(self.root)
        home = self.root / 'config'
        env = patch.dict(os.environ, LITEORCHE_HOME=str(home), PATH='')
        env.start()
        self.addCleanup(env.stop)
        return home / 'profiles.json'

    def test_init_preview_exclusive_and_workflow(self):
        config = self.onboarding()
        self.mock(cli, 'resolve_safe_executable', side_effect=lambda name: '/bin/' + name)
        spawn = self.mock(subprocess, 'Popen', side_effect=AssertionError)
        preview = self.invoke('init', '--workflow', '--dry-run')
        self.assertIn('claude, codex, pi, gemini, agy', preview)
        self.assertIn('omp', preview)
        for item in ('BACKLOG.md', 'DEAD_ENDS.md', 'history/'):
            self.assertIn('workflow/' + item, preview.replace('\\', '/'))
        self.assertFalse(config.parent.exists())
        workflow = self.root / 'workflow'
        self.assertFalse(workflow.exists())
        self.invoke('init')
        self.assertFalse(workflow.exists())
        self.assertEqual(json.loads(config.read_text())['profiles'],
                         {p: {'provider': p} for p in ('claude', 'codex', 'pi', 'gemini', 'agy')})
        self.assertRegex(self.invoke('profiles'), r'codex\s+codex\s+default')
        config.write_text('preserve')
        workflow.mkdir()
        board = workflow / 'BOARD.md'
        board.write_text('in progress')
        self.assertIn('kept unchanged', self.invoke('init', '--workflow'))
        self.assertEqual(config.read_text(), 'preserve')
        self.assertEqual(board.read_text(), 'in progress')
        self.assertTrue((workflow / 'PLAN.md').is_file())
        self.assertTrue((workflow / 'history').is_dir())
        board.unlink()
        self.invoke('init', '--workflow')
        for name, purpose in {
            'PLAN': 'The approved spec and steps for the current task.',
            'BOARD': 'Live status and next step only. Keep this file to at most 20 lines.',
            'NOTES': 'Investigation for the current step only. Do not list to-dos.',
            'BACKLOG': 'Follow-up work only.',
            'DEAD_ENDS': 'Permanent do-not-retry constraints only.',
        }.items():
            title, comment = (workflow / (name + '.md')).read_text().splitlines()
            self.assertRegex(title, r'^# [A-Za-z ]+$')
            self.assertEqual(comment, '<!-- ' + purpose + ' -->')
        spawn.assert_not_called()

    def test_init_settings_preserve_config(self):
        config = self.onboarding()
        self.invoke('init', '--fix-cycles', '5', '--dry-run')
        self.assertFalse(config.exists())
        self.invoke('init', '--fix-cycles', '5')
        doc = json.loads(config.read_text())
        self.assertEqual(doc['settings'], {'fix_cycles': 5})
        doc['settings']['other'] = True
        config.write_text(json.dumps(doc))
        self.invoke('init', '--debate-rounds', '1', '--dry-run')
        self.assertEqual(json.loads(config.read_text()), doc)
        self.invoke('init', '--debate-rounds', '1')
        doc['settings']['debate_rounds'] = 1
        self.assertEqual(json.loads(config.read_text()), doc)

    def test_init_ignores_current_and_relative_path(self):
        config = self.onboarding()
        Path('bin').mkdir()
        for folder in (Path.cwd(), Path('bin')):
            exe = folder / ('pi.exe' if os.name == 'nt' else 'pi')
            exe.touch()
            exe.chmod(0o755)
        os.environ['PATH'] = os.pathsep.join((str(Path.cwd()), '.', 'bin'))
        self.assertIn('No supported CLI', self.invoke('init'))
        self.assertEqual(json.loads(config.read_text())['profiles'], {})

    def test_readme_code_mode_previews_only_and_keeps_uncertainty(self):
        readme = (SCRIPTS.parents[2] / 'README.md').read_text(encoding='utf-8')
        example = readme.split('### Code mode', 1)[1].split('```python', 1)[1].split('```', 1)[0]
        reply = 'x.py:1 evidence\n' * 8 + 'Unverified: missing tests'
        data = dict(ok=True, exit_code=0, result=dict(reply=reply))
        out = StringIO()
        with patch.object(tempfile, 'mkdtemp', return_value=str(self.root)), redirect_stdout(out):
            with patch.object(subprocess, 'run', return_value=Mock(returncode=0, stdout=json.dumps(data).encode())) as run:
                exec(example, {})
            calls = [call.args[0] for call in run.call_args_list]
            self.assertEqual([args[2] for args in calls], ['ask', 'ask', 'run'])
            self.assertIn('--dry-run', calls[-1])
            self.assertEqual(out.getvalue().count('Unverified: missing tests'), 2)
            data['result']['approvals'] = ['approval required']
            with patch.object(subprocess, 'run', return_value=Mock(returncode=0, stdout=json.dumps(data).encode())) as run:
                with self.assertRaisesRegex(SystemExit, 'approval required'):
                    exec(example, {})
                self.assertEqual(run.call_count, 1)

    def test_permissions_exceptions_appear_before_choice(self):
        out = StringIO()
        def choose(prompt):
            self.assertIn('agy defaults to auto (commands run without approval)', out.getvalue())
            self.assertIn('codex uses the workspace sandbox', out.getvalue())
            return '1'
        with redirect_stdout(out), patch('builtins.input', side_effect=choose):
            self.assertEqual(cli.ask_permissions(), 'ask')

    def test_doctor_direct_provider_without_profiles(self):
        self.onboarding()
        self.mock(cli, 'detect_cli', side_effect=lambda name: name if name == 'pi' else None)
        out = self.invoke('doctor', code=1)
        self.assertIn('Profiles: none', out)
        self.assertIn('direct name (authentication unverified): pi', out)

    def test_doctor_local_auth_and_invalid_config(self):
        config = self.onboarding()
        self.mock(Path, 'home', return_value=self.root)
        auth = self.root / '.codex' / 'auth.json'
        auth.parent.mkdir()
        auth.write_text('private-data')
        with patch.dict(os.environ, OPENAI_API_KEY='', CODEX_API_KEY=''):
            out = self.invoke('doctor', code=1)
        self.assertNotIn('direct name', out)
        self.assertIn('credentials file present', out)
        self.assertNotIn('private-data', out)
        self.assertFalse(config.exists())
        Path('.liteorche.json').write_text('{"profiles":{"bad":{"executable":"tool"}}}')
        self.invoke('doctor', code=2)
        self.assertIn('executable', self.error)

    def test_doctor_offline_and_explicit_smoke(self):
        config = self.onboarding()
        self.mock(cli, 'resolve_safe_executable', return_value='/bin/provider')
        self.invoke('init')
        os.environ['OPENAI_API_KEY'] = 'secret-value'
        self.mock(subprocess, 'Popen', side_effect=AssertionError)
        dispatch = self.mock(cli.engine, 'dispatch', return_value='worker')
        probes = self.mock(cli.usage, 'load_and_run_usage_probes')
        out = self.invoke('doctor')
        self.assertIn('Profile codex (codex): OK; auth: environment present', out)
        self.assertNotIn('secret-value', out)
        self.invoke('doctor', '--smoke', code=2)
        self.invoke('doctor', '--profile', 'codex')
        self.invoke('doctor', '--smoke', '--profile', 'unknown', code=2)
        dispatch.assert_not_called()
        probes.assert_not_called()
        self.mock(cli, 'cmd_wait', return_value=0)
        self.mock(cli.engine, 'extract_reply', return_value='OK')
        self.mock(cli.engine, 'archive_quietly')
        self.invoke('doctor', '--smoke', '--profile', 'codex')
        dispatch.assert_called_once()
        self.assertEqual(dispatch.call_args.args[1], {'provider': 'codex', 'read_only': True})
        config.write_text('{"profiles":{"bad":{"provider":"unknown"}}}')
        self.invoke('doctor', code=2)
        self.assertIn('invalid profile', self.error)

    def test_profiles_and_usage(self):
        load = self.mock(cli.profiles, 'load_profiles', return_value=[])
        table = self.mock(cli.profiles, 'format_profiles_table', return_value='table')
        self.assertEqual(self.invoke('profiles'), 'table\n')
        load.assert_called_once_with(project_dir=Path.cwd())
        table.assert_called_once_with([])
        summary = self.mock(cli.usage, 'summarize_usage', return_value={'count': 1})
        self.mock(cli.usage, 'load_and_run_usage_probes', return_value=[
            {'name': 'q', 'status': 'error', 'provider': 'claude', 'error': 'exit code 1: secret'}])
        self.assertEqual(self.invoke('usage', '--since-hours', '1.5'),
                         'q claude ERROR: exit code 1\nledger: empty\n')
        summary.assert_called_once_with(self.root, 1.5)

    def test_pi_and_gemini_launch(self):
        self.mock(cli.rt, 'resolve_safe_executable', side_effect=lambda name: name)
        start = self.mock(cli.engine, 'start')
        with patch.dict(os.environ, {'LITEORCHE_HOME': str(self.root)}):
            for provider in ('pi', 'gemini'):
                with self.subTest(provider=provider):
                    self.invoke('launch', '--run-id', 'r', '--title', 'Task', '--cwd', self.root,
                                '--provider', provider + '/test-model', '--brief-file', self.file)
                    data = start.call_args.args[1]
                    self.assertEqual(data['provider_name'], provider)
                    self.assertEqual(data['cmd'][0], provider)
                    self.assertIn('test-model', data['cmd'])
                    self.assertEqual((data['cmd'] + [data['prompt']]).count('first\nsecond\n'), 1)

    def test_lock_rejects_relative_executable(self):
        with patch('liteorche.orchestration.subprocess.run') as run:
            self.invoke('lock', 'key', '--', './unsafe', code=2)
            run.assert_not_called()

    def test_launch_send(self):
        dispatch = self.mock(cli.engine, 'dispatch', return_value='w')
        self.assertEqual(self.invoke('launch', '--run-id', 'r', '--title', 'Task',
                                     '--provider', 'codex', '--brief-file', self.file), 'w\n')
        run_id, options, prompt, _, _ = dispatch.call_args.args
        self.assertEqual((run_id, options['provider'], options['title']), ('r', 'codex', 'Task'))
        self.assertEqual(prompt, 'first\nsecond\n')
        send = self.mock(cli.engine, 'send')
        self.invoke('send', 'w', '--brief-file', self.file)
        send.assert_called_once_with('w', prompt)
        send.side_effect = TimeoutError('busy')
        self.invoke('send', 'w', '--brief-file', self.file, code=124)
        self.assertIn('send: busy', self.error)

    def test_wait_and_inspect(self):
        store = self.mock(cli.engine, 'lookup').return_value
        wait = self.mock(cli, 'wait_worker', return_value={'status': cli.rt.COMPLETED})
        self.invoke('wait', 'w', '--timeout', '7')
        wait.assert_called_once_with(store, 7)
        self.mock(cli.engine, 'current', return_value={
            'status': 'FAILED', 'usage': {'input_tokens': 2, 'cached_tokens': 3, 'output_tokens': 4}})
        self.assertIn('status: FAILED ctx: 9', self.invoke('inspect', 'w'))
        wait.return_value = {'status': 'FAILED'}
        self.assertIn('FAILED', self.invoke('wait', 'w', code=1))
        wait.side_effect = TimeoutError
        self.assertIn('FAILED', self.invoke('wait', 'w', code=124))

    def test_approve_cancel(self):
        store = Mock(worker_dir=self.root)
        self.mock(cli.engine, 'lookup', return_value=store)
        approve = self.mock(cli.engine, 'approve')
        self.invoke('approve', 'w', '--attempt-id', 'a', '--request-id', 'b',
                    '--decision', 'allow', '--sandbox', 'read-only')
        self.assertEqual(approve.call_args.args, (store, 'a', 'b', 'allow', 'read-only'))
        self.assertIn('out', approve.call_args.kwargs)
        self.mock(cli.engine, 'acquire_lock')
        cancel = self.mock(cli, 'cancel_worker')
        store.read_state.side_effect = [{'status': 'RUNNING'}, {'status': cli.rt.CANCELLED}]
        self.assertEqual(self.invoke('cancel', 'w').strip(), cli.rt.CANCELLED)
        cancel.assert_called_once_with(store)

    def test_archive_cleanup(self):
        worker = self.root / 'runs' / 'r' / 'workers' / 'w'
        worker.mkdir(parents=True)
        (worker / 'state.json').touch()
        store = Mock(worker_id='w')
        store.read_state.return_value = {'status': cli.rt.COMPLETED}
        lookup = self.mock(cli.engine, 'lookup', return_value=store)
        self.mock(cli.engine, 'archived', return_value=False)
        archive = self.mock(cli.engine, 'archive_quietly', return_value=(True, None))
        self.assertIn('ARCHIVED: w', self.invoke('archive', 'r', 'w'))
        lookup.assert_called_once_with('w', 'r')
        archive.assert_called_once_with('w')
        archive.reset_mock()
        self.assertIn('ARCHIVED: 1 SKIPPED_NON_IDLE: none', self.invoke('cleanup', 'r'))
        archive.assert_called_once_with('w')

    def test_engine_commands(self):
        cases = [
            (['reply', 'w', '--tail', '5', '--kind', 'review', '--expect', 's'],
             dict(agent_id='w', tail=5, kind='review', expect='s')),
            (['snapshot', self.file], dict(snap_file=str(self.file))),
            (['check-files', '--snapshot', self.file, '--allow', 'a', 'b',
              '--require-change', '--no-commit'],
             dict(snapshot=str(self.file), allow=['a', 'b'], require_change=True, no_commit=True)),
            (['lock', 'key', 'tool', '--flag'], dict(key='key', command=['tool', '--flag'])),
        ]
        for argv, expected in cases:
            with self.subTest(command=argv[0]):
                handler = self.mock(cli.engine, 'cmd_' + argv[0].replace('-', '_'), return_value=0)
                self.invoke(*argv)
                handler.assert_called_once()
                args = handler.call_args.args[0]
                for key, value in expected.items():
                    self.assertEqual(getattr(args, key), value)

    def test_run_and_batch(self):
        run = self.mock(cli.engine, 'Run')
        run.return_value.execute.return_value = 0
        self.invoke(*self.run_args, '--dry-run')
        run.assert_called_once_with(self.file, self.state, None)
        run.return_value.dry_run.assert_called_once_with()
        run.return_value.execute.assert_not_called()
        self.invoke(*self.run_args, '--run-id', 'r', '--notify-agent', 'w')
        run.assert_called_with(self.file, self.state, 'r')
        self.assertEqual(run.return_value.execute.call_args.args, ('w',))
        self.assertIn('out', run.return_value.execute.call_args.kwargs)
        batch = self.mock(cli.engine, 'Batch')
        batch.return_value.wait.return_value = 0
        self.invoke(*self.batch_args, '--timeout', '8')
        args = batch.call_args.args[0]
        self.assertEqual((args.spec, args.state, args.run_id), (self.file, self.state, 'r'))
        batch.return_value.dispatch.assert_called_once_with()
        self.assertEqual(batch.return_value.wait.call_args.args, (8,))
        self.assertIn('out', batch.return_value.wait.call_args.kwargs)

    def test_reject_dependencies(self):
        self.file.write_text(json.dumps(dict(cwd=str(self.root), batch_index=1,
                                             steps=[{'depends_on': ['previous']} ])), encoding='utf-8')
        for argv in (self.run_args, self.batch_args):
            with self.subTest(command=argv[0]):
                self.invoke(*argv, code=2)
                self.assertIn('depends_on is not supported', self.error)
                self.assertFalse(self.state.exists())

    def test_bad_arguments(self):
        for argv in ([], ['unknown'], ['launch'], ['wait', 'w', '--timeout', 'bad'],
                     ['reply', 'w', '--kind', 'invalid']):
            with self.subTest(args=argv):
                self.invoke(*argv, code=2)
                self.assertTrue(self.error)

    def test_peek_errors(self):
        for argv, message in [([self.state], 'not a file'), ([self.file, '--start', '0'], '--start'),
                              ([self.file, '--lines', '0'], '--lines')]:
            self.invoke('peek', *argv, code=2)
            self.assertIn(message, self.error)
        self.file.write_bytes(b'a\x00b')
        self.invoke('peek', self.file, code=2)
        self.assertIn('binary file', self.error)

    def test_peek_caps(self):
        self.assertEqual(self.invoke('peek', self.file, '--start', '2'), '2: second\n')
        self.file.write_text('x\n' * 201, encoding='utf-8')
        lines = self.invoke('peek', self.file, '--lines', '300').splitlines()
        self.assertEqual(len(lines), 201)
        self.assertEqual(lines[-2:], ['200: x', '[peek truncated]'])
        self.file.write_text(('é' * 500 + '\n') * 12, encoding='utf-8')
        output = self.invoke('peek', self.file)
        self.assertLessEqual(len(output.encode()), 8192)
        self.assertTrue(output.endswith('[peek truncated]\n'))

    def test_ask_and_output_cap(self):
        args = ['ask', '--run-id', 'r', '--provider', 'codex', '--question']
        dispatch = self.mock(cli.engine, 'dispatch', return_value='w')
        self.invoke(*args, ' ', code=2)
        dispatch.assert_not_called()
        store = self.mock(cli.engine, 'lookup').return_value
        wait = self.mock(cli, 'wait_worker', return_value={'status': cli.rt.COMPLETED})
        text = 'é' * 2000 + '\nUnverified: none'
        self.mock(cli.engine, 'extract_reply', return_value=text)
        archive = self.mock(cli.engine, 'archive_quietly')
        self.mock(tempfile, 'gettempdir', return_value=str(self.root))
        output = self.invoke(*args, '@' + str(self.file)).rstrip('\n')
        self.assertTrue(dispatch.call_args.args[1]['read_only'])
        self.assertIn('Question: first\nsecond', dispatch.call_args.args[2])
        wait.assert_called_once_with(store, 180)
        archive.assert_called_once_with('w')
        self.assertLessEqual(len(output.encode()), 2048)
        self.assertIn('[truncated; full log:', output)
        self.assertTrue(output.endswith('Unverified: none'))
        log, = self.root.glob('orche-output-*.log')
        self.assertEqual(log.read_bytes(), text.encode())

    def test_watch_task_metadata_and_legacy_launch(self):
        import datetime
        from liteorche import watch

        now = datetime.datetime.now(datetime.timezone.utc)
        worker = self.root / 'runs/run/workers/internal-worker'
        worker.mkdir(parents=True)
        state = dict(status='COMPLETED', attempt_id='a1', updated_at=now.isoformat())
        (worker / 'state.json').write_text(json.dumps(state))
        launch = worker / 'launch-a1.json'
        spec = dict(title='Old title', cwd=str(self.root))
        launch.write_text(json.dumps(dict(spec=spec)))
        with patch.dict(os.environ, GIT_DIR='other', GIT_WORK_TREE='other'), \
                patch.object(watch, 'resolve_safe_executable', return_value='safe-git') as resolve, \
                patch.object(watch.subprocess, 'run', return_value=Mock(returncode=0, stdout='topic\n')) as git:
            old, = watch.collect(self.root, now, now)
            self.assertEqual((old['title'], old['phase'], old['target']), ('Old title', '-', '-'))
            spec.update(step_title='Task\x1b title', phase='fix', allow=['one.py', 'two.py'])
            launch.write_text(json.dumps(dict(spec=spec)))
            line = watch.render(watch.collect(self.root, now, now), 120)[2]
            for text in ('Task title', 'fix', 'topic', 'one.py +1'):
                self.assertIn(text, line)
            self.assertNotIn('internal-worker', line)
            rows = watch.collect(self.root, now, now, show_all=True)
            self.assertIn('internal-worker', watch.render(rows, 120)[2])
            resolve.assert_called_once_with('git', cwd=str(self.root))
            git.assert_called_once()
            self.assertEqual(git.call_args.args[0][0], 'safe-git')
            for key in ('GIT_DIR', 'GIT_WORK_TREE'):
                self.assertNotIn(key, git.call_args.kwargs['env'])

    def test_watch_hides_archived_stale_and_expired_waiting(self):
        import datetime
        from liteorche import watch as watch_mod

        now = datetime.datetime(2026, 12, 29, 12, 0, 0, tzinfo=datetime.timezone.utc)
        started = now - datetime.timedelta(minutes=1)
        old = (now - datetime.timedelta(seconds=watch_mod.WAITING_EXPIRE_SECONDS + 10)).isoformat()
        recent = (now - datetime.timedelta(seconds=60)).isoformat()
        begin = (now - datetime.timedelta(seconds=watch_mod.WAITING_EXPIRE_SECONDS + 70)).isoformat()

        def make_worker(run_name, wid, state, archived=False):
            wdir = self.root / 'runs' / run_name / 'workers' / wid
            wdir.mkdir(parents=True)
            (wdir / 'state.json').write_text(json.dumps(state), encoding='utf-8')
            if archived:
                (wdir / 'archived.json').write_text('{"archived": true}', encoding='utf-8')
            return wdir

        # Expired RETRY_WITH_APPROVAL: hidden by default, shown with show_all, fixed elapsed.
        make_worker('r1', 'w_retry_exp', {
            'status': cli.rt.RETRY_WITH_APPROVAL, 'attempt_id': 'a1',
            'started_at': begin, 'ended_at': old, 'provider': 'codex',
        })
        # Recent RETRY_WITH_APPROVAL: shown by default, fixed elapsed at ended_at.
        make_worker('r1', 'w_retry_recent', {
            'status': cli.rt.RETRY_WITH_APPROVAL, 'attempt_id': 'a2',
            'started_at': (now - datetime.timedelta(seconds=120)).isoformat(),
            'ended_at': recent, 'provider': 'codex',
        })
        # Stale worker older than KEEP_SECONDS: hidden by default, shown with show_all.
        make_worker('r1', 'w_stale_old', {
            'status': cli.rt.RUNNING, 'attempt_id': 'a3',
            'supervisor_pid': 999999,
            'started_at': begin,
            'updated_at': (now - datetime.timedelta(seconds=watch_mod.KEEP_SECONDS + 10)).isoformat(),
            'provider': 'codex',
        })
        # Archived failed worker: hidden by default, shown with show_all.
        make_worker('r1', 'w_arch', {
            'status': cli.rt.FAILED, 'attempt_id': 'a4',
            'started_at': recent, 'ended_at': recent, 'provider': 'codex',
        }, archived=True)

        with patch.object(watch_mod, '_supervisor_dead',
                          side_effect=lambda s: s.get('supervisor_pid') == 999999):
            default_rows = watch_mod.collect(self.root, started, now)
            all_rows = watch_mod.collect(self.root, started, now, show_all=True)

        self.assertEqual([r['dir'].name for r in default_rows], ['w_retry_recent'])
        self.assertEqual(default_rows[0]['elapsed'], '01:00')
        all_by_name = {r['dir'].name: r for r in all_rows}
        self.assertEqual(set(all_by_name), {'w_retry_exp', 'w_retry_recent', 'w_stale_old', 'w_arch'})
        self.assertEqual(all_by_name['w_retry_exp']['elapsed'], '01:00')

        with patch.object(cli, 'watch', return_value=0) as watch_fn:
            self.invoke('watch', '-1', '-a')
            watch_fn.assert_called_once_with(True, show_all=True)

    def test_cleanup_without_run_id_skips_live_workers(self):
        import datetime
        from liteorche.platform_compat import acquire_lock

        def make_store(run_name, wid, state):
            store = cli.rt.WorkerStore(self.root, run_name, wid)
            store.write_state(state)
            return store

        now = datetime.datetime.now(datetime.timezone.utc)
        fresh = (now - datetime.timedelta(minutes=5)).isoformat()
        expired = (now - datetime.timedelta(seconds=cli.WAITING_EXPIRE_SECONDS + 10)).isoformat()

        stale = make_store('r1', 'w_stale', {'status': cli.rt.RUNNING, 'supervisor_pid': 999999})
        retry_unknown = make_store('r1', 'w_retry', {'status': cli.rt.RETRY_WITH_APPROVAL})
        retry_fresh = make_store('r1', 'w_retry_fresh', {
            'status': cli.rt.RETRY_WITH_APPROVAL, 'ended_at': fresh,
        })
        retry_exp = make_store('r1', 'w_retry_exp', {
            'status': cli.rt.RETRY_WITH_APPROVAL, 'ended_at': expired,
        })
        done = make_store('r2', 'w_done', {'status': cli.rt.COMPLETED})
        live = make_store('r2', 'w_live', {'status': cli.rt.RUNNING, 'supervisor_pid': os.getpid()})
        locked = make_store('r2', 'w_locked', {'status': cli.rt.FAILED})

        with acquire_lock(live.lock_path), acquire_lock(locked.lock_path), \
                patch.object(cli, '_supervisor_dead',
                             side_effect=lambda s: s.get('supervisor_pid') == 999999):
            out = self.invoke('cleanup')

        self.assertEqual(
            out.strip(),
            'ARCHIVED: 3 SKIPPED_NON_IDLE: w_retry(RETRY_WITH_APPROVAL), '
            'w_retry_fresh(RETRY_WITH_APPROVAL), w_live(RUNNING), w_locked(FAILED)',
        )
        self.assertTrue((stale.worker_dir / 'archived.json').exists())
        self.assertTrue((retry_exp.worker_dir / 'archived.json').exists())
        self.assertTrue((done.worker_dir / 'archived.json').exists())
        self.assertFalse((retry_unknown.worker_dir / 'archived.json').exists())
        self.assertFalse((retry_fresh.worker_dir / 'archived.json').exists())
        self.assertFalse((live.worker_dir / 'archived.json').exists())
        self.assertFalse((locked.worker_dir / 'archived.json').exists())

    def test_cleanup_without_run_id_skips_held_dispatch_lock(self):
        from liteorche.platform_compat import acquire_lock

        done_busy = cli.rt.WorkerStore(self.root, 'r1', 'w_busy')
        done_busy.write_state({'status': cli.rt.COMPLETED})
        done_free = cli.rt.WorkerStore(self.root, 'r1', 'w_free')
        done_free.write_state({'status': cli.rt.COMPLETED})

        with acquire_lock(done_busy.worker_dir / 'dispatch.lock'):
            out = self.invoke('cleanup')

        self.assertEqual(out.strip(), 'ARCHIVED: 1 SKIPPED_NON_IDLE: w_busy(COMPLETED)')
        self.assertFalse((done_busy.worker_dir / 'archived.json').exists())
        self.assertTrue((done_free.worker_dir / 'archived.json').exists())
