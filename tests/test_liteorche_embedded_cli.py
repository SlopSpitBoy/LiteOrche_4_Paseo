from contextlib import redirect_stdout
from io import StringIO
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'skills/orche-lite/scripts'))
try:
    from liteorche import cli, platform_compat as compat, supervisor
finally:
    sys.path.pop(0)


class EmbeddedTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name)
        self.claude = self.base / 'Library/Application Support/Claude/claude-code'
        self.codex = self.base / 'ChatGPT.app/Contents/Resources/codex-cli/bin/codex'
        for context in (patch.object(sys, 'platform', 'darwin'),
                        patch.dict(os.environ, PATH='', LITEORCHE_HOME=str(self.base / 'state')),
                        patch.object(compat, '_embedded_base', return_value=self.base)):
            context.start()
            self.addCleanup(context.stop)

    def install(self, path):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.touch()
        path.chmod(0o755)
        return str(path)

    def version(self, number, root=None):
        return (root or self.claude) / number / 'abc123/claude.app/Contents/MacOS/claude'

    def test_path_first(self):
        self.install(self.codex)
        self.install(self.version('2.1.10'))
        folder = self.base / 'bin'
        os.environ['PATH'] = str(folder)
        for name in ('claude', 'codex'):
            expected = self.install(folder / name)
            with patch.object(compat.shutil, 'which', return_value=expected):
                self.assertEqual(cli.detect_cli(name), expected)
            compat._embedded_base.assert_not_called()
            self.assertFalse(compat.is_embedded_cli(name, expected))
            compat._embedded_base.reset_mock()

    def test_macos_codex_user_app_and_system_priority(self):
        user = self.install(self.base / 'Applications' / self.codex.relative_to(self.base))
        self.assertEqual(cli.detect_cli('codex'), user)
        self.assertTrue(compat.is_embedded_cli('codex', user))
        system = self.install(self.codex)
        self.assertEqual(cli.detect_cli('codex'), system)
        self.assertTrue(compat.is_embedded_cli('codex', system))
        self.assertTrue(compat.is_embedded_cli('codex', user))

    def test_exact_layout_and_numeric_order(self):
        self.assertIsNone(cli.detect_cli('codex'))
        self.install(self.codex)
        self.assertEqual(cli.detect_cli('codex'), str(self.codex))
        for number in ('latest', '9.x.1', '3.1', '8..1', '4.0.1-beta'):
            self.install(self.version(number))
        self.install(self.version('9.9.9', self.claude.with_name('claude-code-old')))
        self.assertIsNone(cli.detect_cli('claude'))
        older = self.install(self.version('2.1.9'))
        newest = self.version('2.1.10')
        self.install(newest)
        self.assertEqual(cli.detect_cli('claude'), str(newest))
        self.assertEqual(compat.resolve_safe_executable('claude', cwd=newest.parent), older)
        if os.name != 'nt':
            newest.chmod(0o644)
            self.assertEqual(cli.detect_cli('claude'), older)

    def test_no_fallback_for_other_names_or_platforms(self):
        with patch.object(compat.shutil, 'which', return_value=None):
            for name in ('agy', 'my-claude', 'Claude', './claude', str(self.base / 'claude')):
                self.assertIsNone(cli.detect_cli(name))
        for platform, names in [('linux', ('claude', 'codex')), ('win32', ('Claude', 'claude.exe', 'my-claude', 'agy', 'Codex', 'codex.exe'))]:
            with patch.object(sys, 'platform', platform):
                for name in names:
                    self.assertIsNone(cli.detect_cli(name))
        compat._embedded_base.assert_not_called()

    @patch.object(sys, 'platform', 'win32')
    def test_windows_claude_packages_and_path_priority(self):
        data = self.base / 'Claude-Data'
        root = data / 'claude_a/claude-code'
        for invalid in ('claude_a/claude-code-old/9.9.9', 'other/claude-code/9.9.9',
                        'claude_a/claude-code/9.0', 'claude_a/claude-code/9.0.1-beta'):
            path = self.install(data / invalid / 'abc123/claude.exe')
            self.assertFalse(compat.is_embedded_cli('claude', path))
        self.assertIsNone(cli.detect_cli('claude'))
        self.install(root / '2.1.9/abc123/claude.exe')
        newest = self.install(data / 'claude_b/claude-code/2.1.10/def456/claude.exe')
        self.install(data / 'claude_c/claude-code/2.1.8/abc123/claude.exe')
        self.assertEqual(cli.detect_cli('claude'), newest)
        self.assertTrue(compat.is_embedded_cli('claude', newest))
        self.assertFalse(compat.is_embedded_cli('agy', newest))
        external = self.install(self.base / 'bin/claude.exe')
        os.environ['PATH'] = str(self.base / 'bin')
        compat._embedded_base.reset_mock()
        with patch.object(compat.shutil, 'which', return_value=external):
            self.assertEqual(cli.detect_cli('claude'), external)
        compat._embedded_base.assert_not_called()
        self.assertFalse(compat.is_embedded_cli('claude', external))

    @patch.object(sys, 'platform', 'win32')
    def test_windows_codex_builds_and_path_priority(self):
        root = self.base / 'OpenAI/Codex/bin'
        for build, stamp in [('ffff', 100), ('aaaa', 200), ('bbbb', 200)]:
            path = self.install(root / build / 'codex.exe')
            os.utime(path, (stamp, stamp))
        self.assertEqual(cli.detect_cli('codex'), path)
        self.assertTrue(compat.is_embedded_cli('codex', path))
        self.assertFalse(compat.is_embedded_cli('claude', path))
        if os.name != 'nt':
            os.chmod(path, 0o644)
            self.assertEqual(cli.detect_cli('codex'), str(root / 'aaaa/codex.exe'))
        external = self.install(self.base / 'bin/codex.exe')
        os.environ['PATH'] = str(self.base / 'bin')
        compat._embedded_base.reset_mock()
        with patch.object(compat.shutil, 'which', return_value=external):
            self.assertEqual(cli.detect_cli('codex'), external)
        compat._embedded_base.assert_not_called()
        self.assertFalse(compat.is_embedded_cli('codex', external))

    def test_doctor(self):
        self.install(self.codex)
        output = StringIO()
        with patch.object(cli, 'login_status', return_value='unknown'), \
                patch.object(cli.hooks, 'all_status', return_value={}), redirect_stdout(output):
            cli.cmd_doctor(None)
        self.assertIn('codex: installed (app embedded)', output.getvalue())
        self.assertIn('claude: not found;', output.getvalue())

    def test_update_requires_fresh_launch(self):
        self.install(self.version('2.1.9'))
        config = dict(run_id='run', worker_id='worker', store_root=str(self.base), attempt_id='attempt',
                      spec={'provider': 'claude'}, provider_name='claude', cmd=[cli.detect_cli('claude')])
        file = self.base / 'config.json'
        file.write_text(json.dumps(config), encoding='utf-8')
        newest = self.install(self.version('2.1.10'))
        profile = dict(provider='claude', executable='claude')
        with patch.object(supervisor, 'resolve_profile', return_value=profile), \
                patch.object(supervisor, '_load_adapter'), patch.object(supervisor, 'make_adapter'), \
                patch.object(supervisor, 'run_supervisor', return_value={'status': supervisor.COMPLETED}) as run:
            with self.assertRaisesRegex(ValueError, 'Worker executable changed before launch'):
                supervisor.main([file])
            run.assert_not_called()
            config['cmd'][0] = cli.detect_cli('claude')
            file.write_text(json.dumps(config), encoding='utf-8')
            self.assertEqual(supervisor.main([file]), 0)
            self.assertEqual(run.call_args.args[2], [newest])
