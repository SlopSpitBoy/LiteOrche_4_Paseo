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

SCRIPTS = Path(__file__).resolve().parents[1] / 'skills' / 'orche' / 'scripts'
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

    def test_module_entry(self):
        for arg in ('--help', 'run-id'):
            with self.subTest(arg=arg):
                proc = subprocess.run(
                    [sys.executable, '-m', 'liteorche', arg], cwd=self.root,
                    env=dict(os.environ, PYTHONPATH=str(SCRIPTS)),
                    capture_output=True, text=True, timeout=15)
                self.assertEqual(proc.returncode, 0, proc.stderr)
                if arg == '--help':
                    self.assertIn('Standalone LiteOrche coordinator.', proc.stdout)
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
                    self.assertIn('Standalone LiteOrche coordinator.', proc.stdout)
                    self.assertIn('run-batch', proc.stdout)
                else:
                    self.assertRegex(proc.stdout.strip(), r'^r\d{14}-[0-9a-f]{4}$')

    def test_profiles_and_usage(self):
        load = self.mock(cli.profiles, 'load_profiles', return_value=[])
        table = self.mock(cli.profiles, 'format_profiles_table', return_value='table')
        self.assertEqual(self.invoke('profiles'), 'table\n')
        load.assert_called_once_with(project_dir=Path.cwd())
        table.assert_called_once_with([])
        summary = self.mock(cli.usage, 'summarize_usage', return_value={'count': 1})
        self.mock(cli.usage, 'load_and_run_usage_probes', return_value=['ok'])
        self.assertEqual(json.loads(self.invoke('usage', '--since-hours', '1.5')),
                         {'count': 1, 'probes': ['ok']})
        summary.assert_called_once_with(self.root, 1.5)

    def test_pi_and_gemini_launch(self):
        self.mock(cli.engine, 'shutil').which.return_value = None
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
        approve.assert_called_once_with(store, 'a', 'b', 'allow', 'read-only')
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
        run.return_value.execute.assert_called_once_with('w')
        batch = self.mock(cli.engine, 'Batch')
        batch.return_value.wait.return_value = 0
        self.invoke(*self.batch_args, '--timeout', '8')
        args = batch.call_args.args[0]
        self.assertEqual((args.spec, args.state, args.run_id), (self.file, self.state, 'r'))
        batch.return_value.dispatch.assert_called_once_with()
        batch.return_value.wait.assert_called_once_with(8)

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
        self.assertIn('Question: first\nsecond', dispatch.call_args.args[2])
        wait.assert_called_once_with(store, 180)
        archive.assert_called_once_with('w')
        self.assertLessEqual(len(output.encode()), 2048)
        self.assertIn('[truncated; full log:', output)
        self.assertTrue(output.endswith('Unverified: none'))
        log, = self.root.glob('orche-output-*.log')
        self.assertEqual(log.read_bytes(), text.encode())
