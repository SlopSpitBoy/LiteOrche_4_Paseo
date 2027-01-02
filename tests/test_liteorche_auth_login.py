"""Check sign-in using only simulated provider processes."""

from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
from threading import Barrier
import unittest
from unittest.mock import patch

SCRIPTS = Path(__file__).resolve().parents[1] / 'skills' / 'orche-lite' / 'scripts'
sys.path.insert(0, str(SCRIPTS))
try:
    from liteorche import cli, platform_compat
finally:
    sys.path.pop(0)


PRIVATE = 'private@example.invalid token-private org-private'


def reply(code, stdout='', stderr=PRIVATE):
    return subprocess.CompletedProcess([], code, stdout, stderr)


class LoginTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        keys = {key: '' for names, _ in cli.profiles.AUTH_HINTS.values() for key in names}
        env = patch.dict(os.environ, keys, HOME=temp.name, USERPROFILE=temp.name, LITEORCHE_HOME=temp.name,
                         CODEX_HOME=str(self.root / '.codex'))
        env.start()
        self.addCleanup(env.stop)
        self.output = StringIO()
        for context in (redirect_stdout(self.output), redirect_stderr(self.output)):
            context.__enter__()
            self.addCleanup(context.__exit__, None, None, None)

    def tearDown(self):
        for value in PRIVATE.split():
            self.assertNotIn(value, self.output.getvalue())

    def test_status(self):
        cases = [
            ('claude', reply(0, json.dumps({'loggedIn': True, 'account': PRIVATE})), 'logged_in'),
            ('claude', reply(1, '{"loggedIn":false}'), 'logged_out'),
            ('claude', reply(0, '{"loggedIn":false}'), 'unknown'),
            ('claude', reply(1, '{"loggedIn":0}'), 'unknown'),
            ('claude', reply(1, PRIVATE), 'unknown'),
            ('codex', reply(0), 'logged_in'),
            ('codex', reply(1, 'Not logged in'), 'logged_out'),
            ('codex', reply(1, '', 'NOT LOGGED IN'), 'logged_out'),
            ('codex', reply(1, 'Error checking login status: auth.json'), 'unknown'),
            ('codex', reply(2, 'not logged in'), 'unknown'),
            ('agy', reply(0), 'logged_in'),
            ('agy', reply(1, 'Not signed in'), 'logged_out'),
            ('agy', reply(1, 'not logged in'), 'logged_out'),
            ('agy', reply(1, 'Not signed in', 'Could not verify saved credentials'), 'unknown'),
            ('agy', reply(1, 'unknown option --status'), 'unknown'),
            ('agy', PermissionError(PRIVATE), 'unknown'),
            ('codex', subprocess.TimeoutExpired('test', 5, output=PRIVATE), 'unknown'),
        ]
        for name, result, expected in cases:
            with self.subTest(name=name, expected=expected), patch.object(cli, 'run_process_group', side_effect=[result]) as run:
                self.assertEqual(cli.login_status(name, 'tool'), expected)
                self.assertEqual(run.call_args.kwargs['timeout'], 5)

    def test_windows_timeout_terminates_job_after_wrapper_exits(self):
        with patch.object(platform_compat, 'os', name='windows') as system, \
                patch.object(platform_compat, 'resolve_safe_executable', return_value='tool.cmd'), \
                patch.object(platform_compat, '_windows_job') as create_job, \
                patch.object(subprocess, 'CREATE_NEW_PROCESS_GROUP', 512, create=True), \
                patch.object(subprocess, 'Popen') as popen:
            system.name = 'nt'
            job = create_job.return_value
            job.CREATE_SUSPENDED = 4
            proc = popen.return_value.__enter__.return_value
            proc.poll.return_value = 0
            proc.communicate.side_effect = subprocess.TimeoutExpired('tool.cmd', 5, output=PRIVATE)
            self.assertEqual(cli.login_status('codex', 'tool.cmd'), 'unknown')
            job.start.assert_called_once_with(proc)
            proc.communicate.assert_called_once_with(timeout=5)
            job.terminate.assert_called_once_with()
            job.close.assert_called_once_with()
            self.assertIsNone(proc.stdout)
            self.assertIsNone(proc.stderr)

    def test_codex_custom_provider_preserves_models(self):
        config = self.root / 'config.toml'
        with patch.object(cli, 'detect_cli', return_value='tool'), \
                patch.object(cli, 'run_process_group', return_value=reply(1, 'Not logged in')), \
                patch.object(cli.model_scan, 'scan', return_value='no listing method'):
            for selector in ('model_provider = "azure" # custom', "model_provider = 'local'",
                             'profile = "azure"', 'model_provider = "openai"\n"profile" = "azure"'):
                config.write_text(f'{selector}\nmodel = "configured"\n[profiles.azure]\n'
                                  'model_provider = "azure"\n', encoding='utf-8')
                for options in ({'codex_home': self.root}, {'env': {'CODEX_HOME': str(self.root)}}):
                    catalog = cli.scan_cli_models(only=['codex'], **options)
                    self.assertEqual(catalog.login_status['codex'], 'unknown')
                    self.assertEqual(catalog['codex'], ['configured'])
                with patch.dict(os.environ, CODEX_HOME=str(self.root)):
                    self.assertEqual(cli.login_status('codex', 'tool'), 'unknown')
            config.write_text('model_provider = "openai"\n[profiles.other]\nmodel_provider = "local"\n', encoding='utf-8')
            self.assertEqual(cli.login_status('codex', 'tool', codex_home=self.root), 'logged_out')

    def test_keys_skip_status(self):
        with patch.object(cli, 'run_process_group', side_effect=AssertionError):
            for name, (keys, _) in cli.profiles.AUTH_HINTS.items():
                for key in keys:
                    self.assertEqual(cli.login_status(name, 'tool', {key: PRIVATE}), 'logged_in')
            with patch.dict(os.environ, OPENAI_API_KEY=PRIVATE):
                self.assertEqual(cli.login_status('codex', 'tool'), 'logged_in')

    def test_parallel_scan_and_cached_codex(self):
        barrier = Barrier(3, timeout=3)
        results = {'claude': reply(0, '{"loggedIn":true}'), 'codex': reply(1, 'not logged in'),
                   'agy': reply(1, 'could not verify saved credentials')}

        def status(command, **kwargs):
            barrier.wait()
            return results[command[0]]

        (self.root / 'models_cache.json').write_text('{"models":[{"slug":"cached"}]}', encoding='utf-8')
        with patch.object(cli, 'detect_cli', side_effect=lambda name: name), patch.object(cli, 'run_process_group', side_effect=status), \
                patch.object(cli.model_scan, 'scan', return_value=['available']) as scan:
            catalog = cli.scan_cli_models(self.root, only=results)
            self.assertEqual(scan.call_count, 2)
            self.assertEqual(catalog.login_status, {'claude': 'logged_in', 'agy': 'unknown', 'codex': 'logged_out'})
            self.assertEqual(catalog, {'claude': ['available'], 'agy': ['available'], 'codex': 'logged_out'})
            saved = json.dumps(catalog)
            self.assertNotIn(PRIVATE, saved)
            self.assertIn('orche login codex', cli._scan_failures(json.loads(saved), True, False))
        with patch.object(cli, 'scan_cli_models', return_value=catalog):
            cli.cmd_models(None)
        self.assertIn('orche login codex', self.output.getvalue())

    def test_login_commands_and_recheck(self):
        for name, login, check in [('claude', ['auth', 'login'], ['auth', 'status']),
                                   ('codex', ['login'], ['login', 'status']), ('agy', ['login'], ['login', '--status'])]:
            self.output.seek(0)
            self.output.truncate()
            with patch.object(cli, 'detect_cli', return_value='resolved'), \
                    patch.object(subprocess, 'run', return_value=reply(0, PRIVATE)) as run, \
                    patch.object(cli, 'run_process_group', return_value=reply(0, '{"loggedIn":true}')) as status:
                self.assertEqual(cli.main(['login', name, '--lang', 'ko']), 0)
                self.assertEqual(run.call_args.args[0], ['resolved', *login])
                self.assertEqual(status.call_args.args[0], ['resolved', *check])
                for stream in ('stdout', 'stderr'):
                    self.assertEqual(run.call_args_list[0].kwargs[stream], subprocess.DEVNULL)
                self.assertEqual(self.output.getvalue(), name + ': 로그인됨\n')

    def test_embedded_login_fallback_quotes_full_path(self):
        for platform, name, exe, expected in [
                ('darwin', 'claude', '/Application Support/claude', "'/Application Support/claude' auth login"),
                ('win32', 'codex', r'C:\Local Apps\codex.exe', r'"C:\Local Apps\codex.exe" login')]:
            with patch.object(sys, 'platform', platform), patch.object(cli, 'detect_cli', return_value=exe), \
                    patch.object(cli, 'is_embedded_cli', return_value=True) as embedded, \
                    patch.object(subprocess, 'run', side_effect=subprocess.TimeoutExpired(exe, 120)):
                self.assertEqual(cli.main(['login', name, '--lang', 'en']), 1)
                embedded.assert_called_once_with(name, exe)
                self.assertTrue(self.output.getvalue().rstrip().endswith(expected))

    def test_login_fallbacks(self):
        for exe, results in [(None, []), ('tool', [reply(1, PRIVATE), reply(1, 'not logged in')]),
                             ('tool', [reply(0), reply(1, PRIVATE)]), ('tool', [OSError(PRIVATE)]),
                             ('tool', [subprocess.TimeoutExpired('tool', 120, output=PRIVATE)])]:
            with patch.object(cli, 'detect_cli', return_value=exe), \
                    patch.object(subprocess, 'run', side_effect=results[:1]), \
                    patch.object(cli, 'run_process_group', side_effect=results[1:]):
                start = self.output.tell()
                self.assertEqual(cli.main(['login', 'claude', '--lang', 'en']), 1)
                line = self.output.getvalue()[start:]
                self.assertEqual(len(line.splitlines()), 1)
                self.assertIn('claude auth login', line)

    def test_doctor(self):
        with patch.object(cli, 'detect_cli', side_effect={'codex': 'tool'}.get), \
                patch.object(cli, 'run_process_group', return_value=reply(1, 'not logged in')), \
                patch.object(cli.profiles, 'check_profiles', return_value={}), \
                patch.object(cli.hooks, 'all_status', return_value={}):
            self.assertEqual(cli.main(['doctor']), 1)
        self.assertIn('logged_out', self.output.getvalue())
        self.assertIn('orche login codex', self.output.getvalue())
        self.assertNotIn('direct name', self.output.getvalue())
