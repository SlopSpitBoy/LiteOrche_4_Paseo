"""Exercise chat turns against isolated on-disk wizard progress and settings."""

from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

SCRIPTS = Path(__file__).resolve().parents[1] / 'skills' / 'orche-lite' / 'scripts'
sys.path.insert(0, str(SCRIPTS))
try:
    from liteorche import cli, pi_wake, profiles, setup_wizard as wizard
    from liteorche.wizard_text import render_screen
finally:
    sys.path.pop(0)


class ChatSetupTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name).resolve()
        self.addCleanup(os.chdir, Path.cwd())
        os.chdir(self.root)
        self.home = self.root / 'home'
        self.home.mkdir()
        self.config = self.home / profiles.GLOBAL_FILENAME
        self.pending = self.home / wizard.PENDING
        self.catalog = {'claude': ['opus', 'sonnet', 'haiku'], 'codex': ['gpt-6.3-astra']}
        self.tools = set(self.catalog)
        self.mock(patch.dict(os.environ, LITEORCHE_HOME=str(self.home), PI_CODING_AGENT='',
                             PI_CODING_AGENT_DIR=str(self.root / 'pi'), LITEORCHE_WORKER='',
                             LITEORCHE_DISABLE_EMBEDDED_CLI='1'))
        self.mock(patch.dict(os.environ, CLAUDE_CONFIG_DIR=str(self.root / 'claude'), CODEX_HOME=str(self.root / 'codex')))
        self.mock(patch.object(cli, 'detect_cli', side_effect=lambda name: name if name in self.tools else None))
        self.scan = self.mock(patch.object(cli, 'scan_cli_models', side_effect=lambda: self.catalog))
        self.ensure = self.mock(patch.object(cli, 'ensure_orche_command', return_value=True))
        self.mock(patch.object(cli, '_orche_command_available', return_value=True))

    def mock(self, target):
        self.addCleanup(target.stop)
        return target.start()

    def call(self, *args, code=0):
        out, err = StringIO(), StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            result = cli.main(list(args))
        self.error = err.getvalue()
        self.assertEqual(result, code, (args, self.error))
        return out.getvalue()

    def start(self, mode='auto', lang='ko'):
        return self.call('setup', mode, '--lang', lang)

    def answer(self, value, code=0):
        return self.call('setup', '--answer', value, code=code)

    def existing(self, **extra):
        doc = dict(profiles={}, permissions='ask')
        doc.update(extra)
        self.config.write_text(json.dumps(doc), encoding='utf-8')

    def doc(self):
        return json.loads(self.config.read_text(encoding='utf-8'))

    def state(self):
        return json.loads(self.pending.read_text(encoding='utf-8'))

    def screen(self, step, lang='ko', single=False):
        return render_screen(step, lang, single) + '\n'

    def test_completed_setup_saves_the_conversation_language(self):
        self.existing()
        self.start('2', 'ko')
        with patch.object(cli, '_system_language', return_value='en'):
            self.answer('1')  # The pending language wins over the screen language.
            self.assertEqual(self.doc()['settings']['language'], 'ko')
            self.assertEqual(cli._wizard_language(), 'ko')
            self.start('2', 'en')
            self.assertEqual(self.doc()['settings']['language'], 'ko')  # Not saved until it completes.
            self.answer('1')
            self.assertEqual(self.doc()['settings']['language'], 'en')
            self.call('set', '--parallel', 'off')
            self.assertEqual(self.doc()['settings']['language'], 'en')
            self.call('set', '--parallel', 'auto', '--lang', 'ko')
            self.assertEqual(self.doc()['settings']['language'], 'ko')

    def test_readable_exists_does_not_trust_exists(self):
        self.assertFalse(cli.readable_exists(self.config))
        self.existing()
        with patch.object(Path, 'exists', return_value=False):
            self.assertTrue(cli.readable_exists(self.config))
            with patch.object(Path, 'open', side_effect=PermissionError) as opened:
                with self.assertRaises(PermissionError):
                    cli.readable_exists(self.config)
                opened.assert_called_once_with('rb')

    def test_denied_reads_keep_progress_and_profiles(self):
        self.existing()
        self.start()
        before = self.pending.read_bytes(), self.config.read_bytes()
        original = Path.open

        def guarded(path, mode='r', *args, **kwargs):
            if path == denied and mode.startswith('r'):
                raise PermissionError
            return original(path, mode, *args, **kwargs)

        with patch.object(Path, 'open', guarded), patch.object(cli, '_wizard_language', return_value='en'):
            for denied, label in ((self.pending, 'progress'), (self.config, 'profiles')):
                if denied == self.config:
                    self.assertEqual(self.pending.read_bytes(), before[0])
                    self.pending.unlink()
                out = self.call('profiles', code=2)
                self.assertIn(label + " file can't be read", self.error)
                self.assertEqual('Parallel:' in out, denied == self.pending)
                for args in [('setup',), ('setup', 'restart'), ('set', '--parallel', 'off'),
                             ('init', '--permissions', 'ask')]:
                    self.call(*args, code=2)
                    self.assertIn(str(denied), self.error)
                    self.assertNotIn('Traceback', self.error)
                if denied == self.pending:
                    self.call('setup', 'cancel', '--lang', 'ko', code=2)
                    self.assertIn('설정 진행 파일을 읽을 수 없어 멈췄습니다.', self.error)
                    self.call('wizard', '4-1', code=2)
                    self.assertIn(str(denied), self.error)
                else:
                    self.call('setup', '--lang', 'ko', code=2)
                    self.assertIn('프로필 파일을 읽을 수 없어 멈췄습니다.', self.error)
        self.assertFalse(self.pending.exists())
        self.assertEqual(before[1], self.config.read_bytes())

    def test_write_denied_is_actionable(self):
        self.existing()
        with patch.object(wizard, 'acquire_lock', side_effect=PermissionError):
            self.call('setup', '--lang', 'ko', code=2)
            self.assertIn('샌드박스', self.error)
        with patch.object(cli, '_wizard_language', return_value='en'), \
                patch.object(profiles, '_replace_config', side_effect=PermissionError), \
                patch.object(wizard, 'atomic_write_json', side_effect=PermissionError):
            for args in [('setup',), ('set', '--parallel', 'off'), ('init', '--permissions', 'ask')]:
                self.call(*args, code=2)
                self.assertIn('Write access was blocked.', self.error)
                self.assertNotIn('Traceback', self.error)

    def test_retry_full_view_preserves_successes_and_role(self):
        self.existing()
        self.catalog.update(agy='timed out', pi='scan failed')
        self.start('change-4')
        self.answer('1, 2')
        first = self.answer('1')
        self.assertNotIn('불러오지 못한', first)
        self.assertEqual(self.answer('retry'), first)
        self.scan.assert_called_once_with()
        text = self.answer(str(len(self.state()['values']) + 1))
        self.assertIn('- agy: 응답 시간이 초과되었습니다.', text)
        self.assertIn('- pi: 모델 목록을 읽지 못했습니다.', text)
        self.assertIn('"다시 확인"', text)
        before = self.state()
        self.scan.side_effect = None
        self.scan.return_value = {'agy': ['model'], 'pi': 'scan failed'}
        text = self.answer(' 다시 확인 ')
        self.scan.assert_called_with(only=['agy', 'pi'])
        self.assertIn('`agy`', text)
        self.assertNotIn('- agy:', text)
        after = self.state()
        for key in ('queue', 'roles', 'all_tools'):
            self.assertEqual(before[key], after[key])
        self.assertEqual(after['catalog']['claude'], self.catalog['claude'])

    def test_zero_models_manual_and_retry(self):
        self.existing()
        self.catalog = {'claude': 'Authentication required'}
        text = self.start('4-1', 'en')
        self.assertIn('After fixing the issue, reply "retry"', text)
        self.assertEqual(self.answer('1'), cli.manual_prompt('en') + '\n')
        self.assertEqual(self.answer('back'), text)
        self.scan.side_effect = None
        self.scan.return_value = {'claude': ['opus']}
        self.assertIn('`claude: opus`', self.answer(' ReTrY '))
        self.scan.assert_called_with(only=['claude'])
        self.assertEqual(self.state()['queue'][0], '4-1')

    def test_followup_briefing_exact_screens(self):
        source = self.root / 'briefing.json'
        content = dict(followup=True, task='CSV', parallel='no', finish='local',
                       rounds={'max': 2, 'once': False}, steps=[
                           dict(kind='impl', items=[dict(text='read', provider='a'),
                                                    dict(text='write', provider='a')]),
                           dict(kind='review', text='review', provider='b'),
                           dict(kind='fix', text='fix', reuse=True),
                           dict(kind='check', text='verify')])
        for lang, summary, note, question in (
                ('ko', '**추가 작업:** CSV\n\n'
                       '**담당:** 구현 `a` → 리뷰 `b` (수정 최대 2번)\n\n'
                       '**끝나면:** local', '**참고:** UTF-8; LF', '진행할까요?'),
                ('en', '**Additional work:** CSV\n\n'
                       '**Assigned to:** Implementation `a` → Review `b` (up to 2 fixes)\n\n'
                       '**Finish:** local', '**Note:** UTF-8; LF', 'Proceed?')):
            for mode in ('show', 'confirm'):
                self.existing(settings={'briefing': mode})
                for extra in ({}, {'notes': ['UTF-8', 'LF']}):
                    with self.subTest(lang=lang, mode=mode, notes=bool(extra)):
                        source.write_text(json.dumps(dict(content, **extra)), encoding='utf-8')
                        expected = summary
                        if extra:
                            expected += '\n\n' + note
                        if mode == 'confirm':
                            expected += '\n\n' + question
                        self.assertEqual(self.call('wizard', 'briefing', '--lang', lang,
                                                   '--input', str(source)), expected + '\n')

    def test_full_chat_gates_and_exact_screens(self):
        self.assertEqual(self.start(), self.screen('welcome'))
        self.assertEqual(self.answer('1'), '')
        self.assertEqual(self.start('help'), self.screen('help'))
        self.assertEqual(self.start(), self.screen('welcome'))
        self.scan.assert_not_called()
        for command in [('init', '--permissions', 'bypass'), ('set', '--parallel', 'off'), ('wizard', 'done')]:
            self.call(*command, code=2)
        self.assertEqual(self.answer('시작'), self.screen('1'))
        self.assertEqual(self.answer('9'), self.screen('1'))
        self.assertEqual(self.answer('3'), self.screen('1-2'))
        self.assertEqual(self.answer('3'), self.screen('2'))
        self.assertEqual(self.answer('4'), self.screen('3'))
        text = self.answer('기본값')
        self.assertIn('"AI 추가해줘"', text)
        for step in wizard.ROLES:
            self.assertEqual(self.state()['queue'][0], step)
            self.assertTrue(text.startswith(self.screen(step).split('{models}')[0]))
            self.assertEqual(self.start(lang='en'), text)
            self.assertFalse(self.config.exists())
            text = self.answer('1')
        self.assertIn('대상: claude, codex', text)
        self.assertEqual(self.answer('1'), self.screen('5/6'))
        done = self.answer('2')
        self.assertTrue(done.startswith(self.screen('done')))
        self.assertIn('ChatGPT', done)
        self.assertFalse(self.pending.exists())
        self.assertTrue(Path('workflow/history').is_dir())
        self.assertEqual(set(self.doc()['roles']), set(profiles.ROLE_NAMES))
        self.assertEqual(self.doc()['settings'], dict(finish='merge', parallel='off', briefing='confirm',
                                                     fix_cycles=2, debate_rounds=2, language='ko'))
        self.assertEqual(self.doc()['permissions'], 'ask')
        self.scan.assert_called_once()

    def test_finish_standalone_and_change(self):
        self.existing()
        screen = self.start('1-2')
        self.assertTrue(screen.startswith('**[설정 마법사 — 작업 마무리 방식]**'))
        self.assertEqual(self.answer('5'), screen)
        self.assertIn('작업 마무리 방식: `commit`', self.answer('2'))
        self.assertEqual(self.doc()['settings']['finish'], 'commit')
        self.assertIn('6. Finish mode', self.start('change', 'en'))
        self.assertTrue(self.answer('6').startswith('**[Setup wizard — Finish mode]**'))
        self.assertIn('Finish mode: `local`', self.answer('1'))
        self.assertEqual(self.doc()['settings']['finish'], 'local')
        self.assertEqual(self.call('wizard', '1-2', '--single', '--lang', 'ko'), screen)

    def test_resume_before_finish_was_added(self):
        self.start()
        self.answer('Start')
        pending = self.state()
        pending['queue'].remove('1-2')
        self.pending.write_text(json.dumps(pending), encoding='utf-8')
        self.assertEqual(self.answer('3'), self.screen('2'))
        for reply in ('1', '1', *(['1'] * 6), '2', '1'):
            self.answer(reply)
        self.assertNotIn('finish', self.doc()['settings'])
        self.assertEqual(profiles.load_setting('finish'), 'ask')

    def test_explicit_restarts_always_include_permissions(self):
        self.existing()
        self.assertEqual(self.start('restart', 'en'), (
            'Welcome to **Orche-lite**.\n'
            "This lightweight orchestration skill lets the AI you're chatting with assign tasks to other AIs and review their work.\n\n"
            '- **Save tokens:** Python handles rule-based tasks so AI can focus on decisions and implementation.\n'
            '- **Work in parallel:** Multiple AIs work at once while another AI reviews their results.\n'
            '- **Manage limits and retain context:** Orche-lite assigns models based on remaining usage and saves context in Markdown files.\n\n'
            'Set up once and change your settings anytime.\n'
            'Questions or bug reports: [GitHub Issues](https://github.com/SlopSpitBoy/Orche-lite/issues/new) · '
            '[spitslopboy@gmail.com](mailto:spitslopboy@gmail.com)\n\n'
            '**Type "Start" when you\'re ready.**\n'))
        self.assertEqual(self.answer('Start'), self.screen('1', 'en'))
        self.assertEqual(self.answer('1'), self.screen('1-2', 'en'))
        self.assertEqual(self.answer('4'), self.screen('2', 'en'))
        self.assertEqual(self.start(lang='ko'), self.screen('2', 'en'))
        self.start('cancel')
        self.assertEqual(self.doc()['permissions'], 'ask')
        self.start('change')
        self.assertEqual(self.answer('7'), (
            '**Orche-lite**에 오신 것을 환영합니다.\n'
            '지금 대화 중인 AI가 관제탑이 되어 여러 AI에게 작업을 분배·검토하는 경량 오케스트레이션 스킬입니다.\n\n'
            '- **토큰 절약:** 규칙 작업은 Python 엔진이 처리하고, AI는 판단·구현에만 집중합니다.\n'
            '- **병렬·교차 검증:** 여러 AI가 동시에 작업하고 다른 AI가 검토합니다.\n'
            '- **자동 한도·장기 기억:** 남은 사용량에 맞춰 모델을 배정하고 MD 파일로 맥락을 이어갑니다.\n\n'
            '최초 설정은 한 번만 진행하며, 언제든 바꿀 수 있습니다.\n'
            '문의·제보: [GitHub 이슈](https://github.com/SlopSpitBoy/Orche-lite/issues/new) · '
            '[spitslopboy@gmail.com](mailto:spitslopboy@gmail.com)\n\n'
            '**준비되셨으면 "시작"이라고 입력해 주세요.**\n'))
        self.assertEqual(self.answer('시작'), self.screen('1'))

    def test_legacy_preparation_and_rescan(self):
        self.tools = {'claude'}
        for step in ('0', 'rescan'):
            self.start('restart')
            self.answer('Start')
            state = self.state()
            state['queue'][0] = step
            state['before_install'] = ['claude']
            self.pending.write_text(json.dumps(state), encoding='utf-8')
            if step == '0':
                self.assertIn('1. Claude Code만으로 시작', self.answer('1'))
                self.assertEqual(self.answer('1'), self.screen('1'))
            else:
                self.tools.add('codex')
                self.assertEqual(self.start(), self.screen('1'))

    @patch.object(wizard, '_agy_app_installed', return_value=True)
    def test_agy_guide_skip_and_cancel_before_permissions(self, app):
        for lang, title in [('ko', '**준비: Antigravity CLI (`agy`) 설치 안내**'),
                            ('en', '**Preparation: install Antigravity CLI (`agy`)**')]:
            for confirm in (False, True):
                self.start('restart', lang)
                self.assertIn(title, self.answer('Start'))
                if confirm:
                    self.assertIn(cli.install_command('agy'), self.answer('1'))
                self.assertEqual(self.answer('2'), self.screen('1', lang))
                self.assertIn('agy', self.state()['skipped'])
                self.assertEqual(self.start(lang=lang), self.screen('1', lang))

    @patch.object(wizard, '_agy_app_installed', return_value=True)
    def test_agy_guide_install_and_login(self, app):
        self.start()
        self.answer('시작')
        self.assertIn(cli.install_command('agy'), self.answer('1'))
        self.answer('1', code=2)
        self.tools.add('agy')
        self.catalog['agy'] = 'logged_out'
        self.assertIn('Antigravity CLI (`agy`) 로그인 필요', self.start())
        self.answer('1', code=2)
        self.catalog['agy'] = ['model']
        self.assertEqual(self.start(), self.screen('1'))
        self.assertEqual(self.state()['catalog'], self.catalog)

    @patch.object(wizard, '_agy_app_installed', return_value=True)
    def test_agy_guide_before_single_tool_login(self, app):
        self.tools = {'claude'}
        self.catalog['claude'] = 'logged_out'
        self.start()
        self.assertIn('`agy` CLI 설치하기', self.answer('시작'))
        self.assertIn('Claude Code 로그인 필요', self.answer('2'))
        self.answer('1', code=2)
        self.catalog['claude'] = ['opus']
        self.assertIn('Claude Code만으로 시작', self.start())

    def test_no_tools_app_hint_and_legacy_first_install(self):
        self.tools.clear()
        self.start()
        with patch.object(sys, 'platform', 'darwin'), patch.dict(os.environ, LITEORCHE_DISABLE_EMBEDDED_CLI=''), \
                patch.object(Path, 'home', return_value=self.home), \
                patch.object(Path, 'is_dir', lambda path: path == self.home / 'Applications/Antigravity.app'):
            self.assertTrue(wizard._agy_app_installed())
        with patch.object(wizard, '_agy_app_installed', return_value=True):
            self.assertIn('Antigravity 앱이 설치돼 있지만', self.answer('시작'))
            menu = self.answer('2')
        self.assertNotIn('Antigravity 앱이 설치돼 있지만', menu)
        self.assertIn('4. 나중에 직접 설치하기', menu)
        state = self.state()
        state['queue'][0] = 'rescan'
        state['before_install'] = []
        self.pending.write_text(json.dumps(state), encoding='utf-8')
        self.tools.add('codex')
        self.assertEqual(self.start(), self.screen('1'))

    @patch.object(sys, 'platform', 'win32')
    def test_windows_setup(self):
        self.tools.clear()
        self.start(lang='en')
        self.answer('Start')
        for choice, url in [('1', 'claude.ai/install.ps1'), ('2', 'chatgpt.com/codex/install.ps1'),
                            ('3', 'antigravity.google/cli/install.ps1')]:
            self.assertIn(f'irm https://{url} | iex', self.answer(choice))
            self.answer('2')
        with patch.dict(os.environ, LOCALAPPDATA=str(self.root), LITEORCHE_DISABLE_EMBEDDED_CLI=''):
            for app in (None, self.root / 'Programs/Antigravity', Path(r'C:\Program Files\Antigravity')):
                with patch.object(Path, 'is_dir', lambda path: path == app):
                    self.assertEqual(wizard._agy_app_installed(), app is not None)

    def test_no_tools_install_and_login(self):
        self.tools.clear()
        self.start(lang='en')
        menu = self.answer('Start')
        self.assertIn('No AI tools are ready', menu)
        self.assertNotIn('app is installed', menu)
        self.assertIn('4. Install later on my own', menu)
        self.assertEqual(self.answer('4'), '')
        self.assertEqual(self.start(), menu)
        self.assertIn(cli.install_command('agy'), self.answer('3'))
        self.assertEqual(self.answer('2'), menu)
        self.assertIn('Confirm Codex CLI installation', self.answer('2'))
        self.answer('1', code=2)
        self.assertIn(cli.install_command('codex'), self.error)
        self.tools.add('codex')
        self.catalog['codex'] = 'logged_out'
        self.assertIn('Preparation: sign in to Codex CLI', self.start())
        self.answer('1', code=2)
        self.assertIn('orche login codex', self.error)
        self.catalog['codex'] = ['model']
        self.assertIn('Start with Codex CLI only', self.start())
        self.assertEqual(self.answer('1'), self.screen('1', 'en'))

    def test_skip_logins_and_add_menu(self):
        self.tools.add('agy')
        self.catalog.update(claude='logged_out', codex='logged_out', agy=['model'])
        self.start()
        self.assertIn('로그인 필요', self.answer('시작'))
        self.assertIn('로그인 필요', self.answer('2'))
        self.assertIn('1개입니다.', self.answer('2'))
        self.assertEqual(self.state()['catalog'], {'agy': ['model']})
        self.assertIn('3. 추가하지 않기', self.answer('2'))
        self.assertIn('로그인 필요', self.answer('1'))
        self.assertEqual(self.state()['target'], 'claude')
        self.answer('2')
        self.answer('2')
        self.assertEqual(self.answer('3'), self.screen('1'))

    def test_retry_skipped_login_without_reinstall(self):
        self.tools = {'claude'}
        self.catalog = {'claude': 'logged_out'}
        self.start(lang='en')
        login = self.answer('Start')
        menu = self.answer('2')
        self.assertIn('Choose a tool to install', menu)
        self.assertEqual(self.answer('1'), login)
        self.assertEqual(self.answer('2'), menu)
        self.assertEqual(self.state()['skipped'], ['claude'])
        self.assertEqual(self.answer('1'), login)
        self.answer('1', code=2)
        self.assertIn('orche login claude', self.error)
        self.catalog['claude'] = ['opus']
        self.assertIn('Start with Claude Code only', self.start())
        self.assertEqual(self.state()['catalog'], self.catalog)

    def test_add_ai_reinstall_preserves_saved_profile(self):
        self.existing(profiles={'codex': {'provider': 'codex', 'model': 'existing'}})
        before = self.config.read_bytes()
        self.tools = {'claude'}
        self.start('add-ai', 'en')
        self.answer('1')
        self.answer('1', code=2)
        self.tools.add('codex')
        self.assertIn('Added Codex CLI', self.start())
        self.assertEqual(self.config.read_bytes(), before)
        self.assertFalse(self.pending.exists())
        self.assertEqual(self.start(), self.screen('change'))

    def test_add_ai_reinstall_preserves_flat_profile(self):
        flat = {'codex': {'provider': 'codex', 'model': 'existing'}}
        self.config.write_text(json.dumps(flat), encoding='utf-8')
        self.tools = {'claude'}
        self.start('add-ai', 'en')
        self.answer('1')
        self.answer('1', code=2)
        self.tools.add('codex')
        self.assertIn('Added Codex CLI', self.start())
        self.assertEqual(self.doc(), flat)
        self.assertFalse(self.pending.exists())

    def test_add_ai_only(self):
        self.existing()
        self.tools = {'claude'}
        menu = self.start('add-ai', 'en')
        self.assertIn('1. Codex CLI', menu)
        self.assertIn("3. Don't add", menu)
        self.assertNotIn('Claude Code', menu)
        self.assertIn(cli.install_command('codex'), self.answer('1'))
        self.answer('1', code=2)
        self.tools.add('codex')
        self.assertIn('Added Codex CLI', self.start())
        self.assertIn('codex', self.doc()['profiles'])
        self.assertFalse(self.pending.exists())
        self.assertEqual(self.start(), self.screen('change'))

    def test_repeat_answers(self):
        self.existing()
        text = self.start('3')
        for answer in ('3단계가 뭐야?', '아니 1번 말고 설명해줘', '무한 반복은 싫어', '2', '2번',
                       '2번으로 할게', 'no 5', 'what is 3?', '-2', '0', '3.5'):
            self.assertEqual(self.answer(answer), text, answer)
            self.assertNotIn('settings', self.doc())
        for answer, expected in [('1번', (2, 2)), ('둘 다 3번', (3, 3)),
                                 ('검토 수정 5회, 토론은 결론이 나올 때까지', (5, 'until-agreed')),
                                 ('5 review rounds and 3 debate rounds', (5, 3)),
                                 ('5 rounds of review and fixes, debate until they reach a conclusion', (5, 'until-agreed')),
                                 ('검토·수정 통과할 때까지', ('until-pass', 2)),
                                 ('debate 5 times', (2, 5)),
                                 ('repeat without limit until the review passes', ('until-pass', 2)),
                                 ('repeat without limit until they reach a conclusion', (2, 'until-agreed')),
                                 ('until-pass, until-agreed', ('until-pass', 'until-agreed'))]:
            self.assertEqual(wizard._counts(answer), expected, answer)
        self.answer('1번')
        self.assertEqual(self.doc()['settings'], dict(fix_cycles=2, debate_rounds=2, language='ko'))

    def propose(self, text, code=0):
        return self.call('setup', '--propose', text, code=code)

    def test_mixed_exact_and_proposed_model_numbers(self):
        self.catalog['claude'].append('claude-sonnet-5-6')
        self.catalog['gemini'] = ['gemini-4-neon-high']
        self.tools.add('gemini')
        raw = '1,3,클로드 5.6소넷까지'
        for reply in ('1, 3, claude-sonnet-5-6', '1，3、claude:claude-sonnet-5-6', raw):
            self.existing()
            self.start('4-1')
            values = self.state()['values']
            expected = [values[0], values[2], 'claude:claude-sonnet-5-6']
            output = self.answer(reply)
            if reply == raw:
                self.assertTrue(output.startswith('UNRESOLVED: "클로드 5.6소넷까지"'))
                self.assertIn(expected[-1], output)
                self.assertEqual(self.state()['unresolved']['picks'], expected[:2])
                screen = self.propose(expected[-1] + ', ' + expected[0])
                bullets = ''.join('- `' + p.replace(':', ': ') + '`\n' for p in expected)
                self.assertEqual(screen, '입력: ' + raw + '\n' + bullets + '1. 이대로 선택\n2. 다시 선택\n')
                self.assertNotIn('roles', self.doc())
                self.assertEqual(self.state()['roles'], {})
                self.propose(expected[0], code=2)
                for invalid in ('opus', '1,2', 'yes', 'retry'):
                    self.assertEqual(self.answer(invalid), screen)
                self.answer('1')
            self.assertEqual([p['provider'] + ':' + p['model'] for p in self.doc()['roles']['planner']], expected)

    def test_proposal_restore_and_carried_picks(self):
        self.existing()
        root = self.start('4-1', 'en')
        for raw in ('?', 'opus？', '99', '0', '99，0', '', 'retry', 'back', '3,opus'):
            self.assertEqual(self.answer(raw), root)
            self.assertNotIn('unresolved', self.state())
        groups = self.answer('1,3')
        self.assertEqual(self.answer('1,opus'), groups)
        tool = self.answer('1')
        self.answer('something else')
        self.assertTrue(self.state()['unresolved']['view'].startswith('tool:'))
        self.assertIn('1. Use these\n2. Choose again', self.propose('claude:sonnet'))
        self.assertEqual(self.answer('2'), tool)
        manual = self.answer('2,' + str(len(self.state()['values']) + 1))
        self.assertEqual(self.answer('1,opus'), manual)
        for back in ('뒤로', 'back'):
            self.answer('`something`\nelse' + 'x' * 250)
            pending = self.state()['unresolved']
            self.assertEqual(pending['view'], 'manual')
            self.assertEqual(pending['picks'], self.state()['picks'] + self.state()['manual'])
            self.assertEqual(len(pending['raw']), 200)
            self.assertTrue(pending['raw'].isprintable())
            self.assertIn(r'Input: \`something\` else', self.propose('claude:haiku'))
            self.assertEqual(self.answer(back), manual)

    def test_one_shot_proposal_gate(self):
        self.existing()
        self.start('3')
        self.answer('something')
        self.propose('claude:opus', code=2)
        self.call('setup', 'cancel')
        root = self.start('4-1', 'en')
        fallback = 'I could not match that model. Reply with numbers or `tool: model`.\n' + root
        self.propose('claude:opus', code=2)
        for invalid in ('', 'opus', 'claude:invented', 'claude:opus, codex:fake'):
            self.answer('something')
            self.assertEqual(self.propose(invalid), fallback)
            self.assertNotIn('unresolved', self.state())
            self.propose('claude:opus', code=2)
        self.answer('something')
        self.assertEqual(self.call('setup'), fallback)
        self.propose('claude:opus', code=2)
        self.answer('something')
        self.answer('99')
        self.propose('claude:opus', code=2)

    def test_stale_proposals_and_deferred_role_save(self):
        self.existing()
        self.start('change-4')
        self.answer('1,2')
        for key, stale in (('step', '4-2'), ('view', 'manual')):
            self.answer('pick the top model')
            state = self.state()
            state['unresolved'][key] = stale
            self.pending.write_text(json.dumps(state), encoding='utf-8')
            self.propose('claude:opus', code=2)
            self.assertNotIn('unresolved', self.state())
        self.answer('pick the top model')
        self.propose('claude:opus')
        self.answer('1')
        self.assertEqual(self.state()['queue'][0], '4-2')
        self.assertEqual(self.state()['roles']['planner'], [dict(provider='claude', model='opus')])
        self.assertNotIn('roles', self.doc())
        self.assertNotIn('confirm_proposal', self.state())

    def test_proposal_exclusions_and_duplicate_tools(self):
        self.existing()
        self.catalog.update(dsh=['deepseek-v4-flash'], omp=['opus'], other=['opus', 'codex-auto-review'])
        root = self.start('4-4')
        for pair in ('dsh:deepseek-v4-flash', 'omp:opus', 'other:codex-auto-review'):
            self.assertNotIn(pair, self.answer('another model'))
            self.assertTrue(self.propose(pair).endswith(root))
            self.assertNotIn('confirm_proposal', self.state())
        self.answer('opus')
        output = self.propose('claude:opus')
        self.assertIn('`claude: opus`, `other: opus`', output)
        self.assertTrue(output.endswith(root))
        self.answer('please pick opus with Claude')
        self.assertIn('1. 이대로 선택', self.propose('claude:opus'))

    def test_generic_proposal_requires_literal_id(self):
        self.existing(providers={'custom': {'command': ['custom-cli'], 'write_args': [], 'format': 'text'}})
        root = self.start('4-1')
        self.answer('choose model-12')
        self.assertTrue(self.propose('custom:model-1').endswith(root))
        self.answer('choose model-12')
        self.assertIn('- `custom: model-12`', self.propose('custom:model-12'))

    def test_manual_exact_names_multiple_and_generic(self):
        self.existing(providers={'custom': {'command': ['custom-cli'], 'write_args': [], 'format': 'text'}})
        self.tools.add('custom-cli')
        text = self.start('4-1')
        for answer in ('opus가 뭐야?', 'opus는 비싸서 싫어', 'No, not opus', 'opus 말고',
                       'claude의 opus 말고 다른 걸로 해줘', 'claude의 opus랑 codex의 gpt로 해줘',
                       'Use anything except opus from claude', 'claude:설명해줘', 'custom의 abc로 해줘',
                       'claude-sonnet-4-5', 'claude:bad name', 'claude:opus,', 'claude:opus, bad:x'):
            output = self.answer(answer)
            if output.startswith('UNRESOLVED:'):
                self.assertTrue(self.call('setup').endswith(text))
            else:
                self.assertEqual(output, text, answer)
            self.assertEqual(self.state()['roles'], {})
        prompt = self.answer(str(len(self.state()['values']) + 2))
        self.assertIn('**직접 입력**', prompt)
        self.assertNotEqual(prompt, text)
        self.assertEqual(self.start(), prompt)
        self.assertEqual(self.answer('opus가 뭐야?'), prompt)
        self.answer('claude:opus, codex:gpt-6.3-astra, custom:model-1')
        self.assertEqual(self.doc()['roles']['planner'], [dict(provider='claude', model='opus'),
                         dict(provider='codex', model='gpt-6.3-astra'), dict(provider='custom', model='model-1')])
        self.ensure.assert_called_once()

    def test_scanned_names_and_displayed_reasoning_aliases(self):
        catalog = {'agy': ['gemini-4-neon-high', 'gemini-4-neon-low'], 'muse': ['muse-spark']}
        for reply in ('gemini-4-neon', 'gemini-4-neon-high', 'agy의 gemini-4-neon으로 해줘'):
            self.assertEqual(wizard._manual(reply, catalog, False), ['agy:gemini-4-neon'])
        for reply in ('muse의 muse spark로 해줘.', 'Use Muse Spark from Muse.'):
            self.assertEqual(wizard._manual(reply, catalog, False), ['muse:muse-spark'])
        catalog['other'] = ['gemini-4-neon']
        self.assertIsNone(wizard._manual('gemini-4-neon', catalog, False))

    def test_patch_paths_only_for_registered_providers(self):
        self.existing(providers={'dsh': {'command': ['dsh'], 'write_args': [], 'format': 'text'}})
        self.tools.add('dsh')
        self.start('4-1')
        paths = ['/absolute/path/to/model.yml', r'C:\AI Tools\모델\model.yml']
        self.answer(', '.join('dsh:' + path for path in paths))
        self.assertEqual([p['model'] for p in self.doc()['roles']['planner']], paths)
        self.assertIsNone(wizard._manual('claude:' + paths[0], self.catalog, False))

    def test_custom_only_without_scanned_models(self):
        self.existing(providers={'custom': {'command': ['custom-cli'], 'write_args': [], 'format': 'text'}})
        self.tools = {'custom-cli'}
        self.catalog = {}
        text = self.start('4-1')
        self.assertNotIn('전체 보기', text)
        self.assertIn('1. **직접 입력**', text)
        self.answer('custom:model-1')
        self.assertEqual(self.doc()['roles']['planner'][0]['provider'], 'custom')

    def test_back_discards_stale_numbers(self):
        self.existing()
        text = self.start('4-1')
        self.assertEqual(len(self.state()['values']), 2)
        groups = self.answer('1, 3')
        self.assertIn('도구를 골라', groups)
        self.answer('1')
        self.assertEqual(self.answer('뒤로'), groups)
        self.assertEqual(self.answer('back'), text)
        self.answer('1, 4')
        self.assertEqual(self.answer('뒤로'), text)
        self.answer('2')
        self.assertEqual(self.doc()['roles']['planner'], [dict(provider='codex', model='gpt-6.3-astra')])

    def test_only_excluded_review_models(self):
        self.existing()
        self.catalog = {'dsh': ['deepseek-v4-flash']}
        text = self.start('4-4')
        self.assertNotIn('전체 보기', text)
        self.assertIn('1. **직접 입력**', text)
        prompt = self.answer('1')
        self.assertIn('Candidates: []', self.answer('dsh:deepseek-v4-flash'))
        self.assertTrue(self.propose('dsh:deepseek-v4-flash').endswith(prompt))

    def test_extra_cli_only_first_setup(self):
        self.tools = {'opencode'}
        self.catalog = {'opencode': ['opus', 'sonnet', 'haiku']}
        self.start()
        for reply in ('Start', '1', '3', '4', '1', '1', *(['1'] * 6)):
            text = self.answer(reply)
        self.assertEqual(text, self.screen('5/6'))
        self.assertEqual(self.answer('1'), self.screen('done'))
        self.assertEqual(self.doc()['roles']['planner'][0]['provider'], 'opencode')

    def test_selected_only_and_failure_retry(self):
        self.existing(profiles={'old': {'provider': 'gemini'}})
        self.start('4-1')
        self.answer('1')
        self.assertEqual(self.doc()['profiles']['old']['provider'], 'gemini')
        self.start('4-2')
        before = self.config.read_bytes()
        self.tools.remove('claude')
        self.answer('1', code=2)
        self.assertEqual(self.config.read_bytes(), before)
        self.assertTrue(self.pending.exists())
        self.tools.add('claude')
        self.answer('1')
        self.assertFalse(self.pending.exists())

    def test_failed_first_save_does_not_bypass_welcome(self):
        self.start()
        for reply in ('Start', '3', '4', '1', '1', *(['1'] * 6)):
            self.answer(reply)
        self.answer('2')
        self.tools.clear()
        self.answer('1', code=2)
        self.assertFalse(self.config.exists())
        self.assertFalse(Path('workflow').exists())
        self.start('cancel')
        self.assertEqual(self.start(), self.screen('welcome'))

    def test_guard_step_before_first_setup_starts_full_setup(self):
        self.assertEqual(self.start('4-8'), self.screen('welcome'))
        self.assertEqual(self.answer('Start'), self.screen('1'))
        self.assertTrue(self.state()['full'])
        self.assertFalse(self.config.exists())

    def test_guard_skip_explicit_retry_and_no_targets(self):
        self.existing()
        self.assertIn('2. Skip', self.start('4-8', 'en'))
        self.assertIn('skipped', self.answer('2'))
        self.assertTrue(profiles.guard_hooks_skipped())
        self.assertNotIn('Guard hooks:', self.call('profiles'))
        self.assertIn('Targets: claude, codex', self.start('4-8', 'en'))
        notice = self.answer('1').strip().split('\n\n')[-1].splitlines()
        self.assertEqual(len(notice), 3)
        self.assertIn('one-time manual approval', notice[0])
        self.assertIn('ChatGPT desktop app', notice[1])
        self.assertIn('`codex`', notice[2])
        self.assertIn('`/hooks`', notice[2])
        self.assertFalse(profiles.guard_hooks_skipped())
        self.assertIn('No guard hooks', self.start('4-8', 'en'))
        self.assertFalse(self.pending.exists())

    def test_guard_modified_codex_excluded(self):
        self.existing()
        path = cli.hooks.target('codex')
        path.parent.mkdir()
        path.write_bytes(b'invalid')
        self.assertNotIn('codex', self.start('4-8'))
        result = self.answer('1')
        self.assertIn('claude: 설치 완료', result)
        self.assertNotIn('/hooks', result)
        self.assertEqual(path.read_bytes(), b'invalid')

    def test_guard_partial_failure_after_save(self):
        self.start(lang='en')
        for reply in ('Start', '3', '4', '1', '1', *(['1'] * 6), '1'):
            self.answer(reply)
        cli.hooks.target('claude').parent.touch()
        result = self.answer('1')
        self.assertIn('claude: installation failed', result)
        self.assertIn('codex: installed', result)
        self.assertIn('/hooks', result)
        self.assertEqual(self.doc()['settings']['briefing'], 'show')
        self.assertEqual(self.doc()['permissions'], 'ask')

    def test_pi_change_failure_then_skip_one_write(self):
        self.existing()
        before = self.config.read_bytes()
        self.tools.add('pi')
        self.start('4-1')
        self.assertIn('Pi', self.answer('1'))
        with patch.object(pi_wake, 'manage', side_effect=ValueError('modified')):
            self.answer('1', code=2)
        self.assertEqual(self.config.read_bytes(), before)
        self.assertEqual(self.state()['queue'], ['4-7'])
        with patch.object(profiles, '_replace_config', wraps=profiles._replace_config) as save:
            self.answer('2')
            save.assert_called_once()
        self.assertTrue(self.doc()['settings']['skip_pi_wake'])
        self.assertIn('planner', self.doc()['roles'])

    def test_pi_standalone_and_save_failure(self):
        self.existing()
        self.tools.add('pi')
        self.start('4-7')
        self.assertIn('설치 안 함', self.answer('2'))
        self.assertFalse(self.pending.exists())
        self.start('4-7')
        before = self.config.read_bytes()
        with patch.object(profiles, '_replace_config', side_effect=ValueError('write failed')):
            self.answer('1', code=2)
        self.assertFalse(pi_wake.target().exists())
        self.assertEqual(self.config.read_bytes(), before)
        self.assertTrue(self.pending.exists())
        self.assertIn('/reload', self.answer('1'))
        self.assertTrue(pi_wake.target().is_file())
        self.assertNotIn('skip_pi_wake', self.doc()['settings'])

    def test_workflow_retry_preserves_pi_notice_without_saving_again(self):
        self.tools.add('pi')
        self.start()
        for reply in ('Start', '3', '4', '1', '1', *(['1'] * 6), '1'):
            self.answer(reply)
        self.answer('1')
        with patch.object(cli, 'prepare_workflow', side_effect=PermissionError('not writable')):
            self.answer('1', code=2)
        self.assertTrue(pi_wake.target().exists())
        self.assertTrue(self.pending.exists())
        with patch.object(cli, 'save_choices', side_effect=AssertionError('duplicate save')):
            with patch.object(cli.hooks, 'manage', side_effect=AssertionError('duplicate install')):
                result = self.start()
            self.assertIn('/reload', result)
            self.assertIn('codex: 설치 완료', result)
            self.assertIn('/hooks', result)
        self.assertFalse(self.pending.exists())
        self.assertTrue(Path('workflow/history').is_dir())

    def test_missing_project_resume_message(self):
        self.start()
        state = self.state()
        state['cwd'] = str(self.home / 'gone')
        self.pending.write_text(json.dumps(state), encoding='utf-8')
        self.call('setup', code=2)
        self.assertIn('Resume in the original project or restart setup.', self.error)
        self.assertTrue(self.pending.exists())

    def test_resume_same_directory_other_spelling(self):
        self.start()
        state = self.state()
        state['cwd'] = str(self.home / '..')
        self.pending.write_text(json.dumps(state), encoding='utf-8')
        self.assertEqual(self.answer('Start'), self.screen('1'))
