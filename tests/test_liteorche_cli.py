"""Exercise the standalone CLI without launching providers or Git."""

from argparse import Namespace
from concurrent.futures import ThreadPoolExecutor
from contextlib import redirect_stderr, redirect_stdout
from io import BytesIO, StringIO, TextIOWrapper
from threading import Barrier
from types import SimpleNamespace
import ctypes
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import Mock, patch

SCRIPTS = Path(__file__).resolve().parents[1] / 'skills' / 'orche-lite' / 'scripts'
sys.path.insert(0, str(SCRIPTS))
try:
    from liteorche import cli
    from liteorche.wizard_text import CHANGED_PI, SCREENS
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
        env = patch.dict(os.environ, LITEORCHE_HOME=str(self.root / 'isolated'),
                         LITEORCHE_DISABLE_EMBEDDED_CLI='1')
        env.start()
        self.addCleanup(env.stop)
        self.run_args = ['run', '--plan', self.file, '--state', self.state]
        self.batch_args = ['run-batch', '--spec', self.file, '--run-id', 'r',
                           '--state', self.state]
        self.mock(cli.rt, 'runtime_root', return_value=self.root)
        self.mock(cli.engine, 'file_lock')

    def test_main_reconfigures_cp949_pipes(self):
        with TextIOWrapper(BytesIO(), encoding='cp949') as out, \
                TextIOWrapper(BytesIO(), encoding='cp949') as err, \
                redirect_stdout(out), redirect_stderr(err):
            self.assertEqual(cli.main(['wizard', 'change', '--lang', 'ko']), 0)
            for stream in (out, err):
                self.assertEqual((stream.encoding, stream.errors), ('utf-8', 'replace'))
                stream.write('— →')
                stream.flush()
                self.assertTrue(stream.buffer.getvalue().decode('utf-8').endswith('— →'))

    def test_main_ignores_unavailable_reconfigure(self):
        for error in (AttributeError, OSError, ValueError):
            stream = Mock()
            stream.reconfigure.side_effect = error
            with redirect_stderr(stream), redirect_stdout(StringIO()):
                self.assertEqual(cli.main(['wizard', 'change', '--lang', 'en']), 0)
            stream.reconfigure.assert_called_once_with(encoding='utf-8', errors='replace')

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

    def test_setup_proposal_requires_pending_reply_and_excludes_answer(self):
        self.invoke('setup', '--propose', 'claude:opus', code=2)
        self.assertIn('No matching unresolved', self.error)
        self.invoke('setup', '--answer', '1', '--propose', 'claude:opus', code=2)
        self.assertIn('not allowed with argument', self.error)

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

    def test_detached_batch_forwards_and_enforces_max_usage(self):
        self.mock(cli.detach, '_validate')
        step = dict(step_id='check', title='Check', kind='review', provider='claude',
                    brief_file='unused', cwd=str(self.root))
        self.file.write_text(json.dumps(dict(batch_index=1, steps=[step])), encoding='utf-8')
        probes = self.mock(cli.engine.usage, 'load_and_run_usage_probes')
        dispatch = self.mock(cli.engine, 'dispatch')

        def start_child(command, **kwargs):
            job = json.loads(command[-1])
            self.assertEqual(job['command'], 'run-batch')
            args = Namespace(**job['args'])
            self.assertEqual(args.max_usage, 75)
            args.spec, args.state = Path(args.spec), Path(args.state)
            for entries in ([], [dict(provider='claude', status='ok', remaining_percent=20)]):
                probes.return_value = entries
                with self.assertRaisesRegex(ValueError, 'claude quota'):
                    cli.engine.Batch(args).dispatch()
            dispatch.assert_not_called()
            cli.detach.atomic_write_json(cli.detach.record_path(self.state),
                                         {'launch_id': job['launch_id'], 'status': 'running'})
            return Mock(poll=Mock(return_value=None))

        launch = self.mock(cli.detach, 'detached_popen', side_effect=start_child)
        self.invoke('batch', self.file, self.state, '-d', '--max-usage', '75')
        launch.assert_called_once()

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
        env = patch.dict(os.environ, LITEORCHE_HOME=str(home), PATH='', HOME=str(self.root),
                         USERPROFILE=str(self.root), PI_CODING_AGENT_DIR='', PI_CODING_AGENT='',
                         LITEORCHE_WORKER='')
        env.start()
        self.addCleanup(env.stop)
        return home / 'profiles.json'

    def test_extra_cli_hints(self):
        self.onboarding()
        found = set()
        self.mock(cli, 'detect_cli', side_effect=lambda name: name in found)
        hint = 'Detected extra CLIs (connect as generic): '
        for args, code in [(('init', '-n'), 0), (('doctor',), 1)]:
            found.clear()
            self.assertNotIn(hint, self.invoke(*args, code=code))
            found.update(('dsh', 'aider'))
            self.assertIn(hint + 'dsh, aider', self.invoke(*args, code=code))

    def test_wizard_exact_single_language_screens(self):
        self.onboarding()
        self.mock(cli, '_orche_command_available', return_value=True)
        self.mock(cli, 'scan_cli_models', return_value={
            'claude': ['opus', 'sonnet'], 'codex': [], 'pi': ['small'], 'agy': ['model-1'],
            'gemini': ['other'], 'extra': 'timeout', 'codex-auto-review': ['x']})
        choices = ('opus', 'sonnet', 'opus', 'sonnet', 'opus', None)
        for step, screens in SCREENS.items():
            for lang, screen in zip(('ko', 'en'), screens):
                args = ['wizard', step, '--lang', lang]
                expected = screen + '\n'
                if step in cli._TIERS:
                    value = choices[int(step[-1]) - 1]
                    lines = []
                    if value:
                        lines.append(f'1. `claude: {value}`')
                    number = 2 if value else 1
                    lines.append(f'{number}. **' + ('전체 보기**' if lang == 'ko' else 'View all**'))
                    expected = expected.format(models='\n'.join(lines), n=number + 1)
                if step == 'changed':
                    args += ['--item', 'Reviewer: `claude: opus`', '--pi-installed']
                    expected = expected.format(
                        changes='- Reviewer: `claude: opus`',
                        pi=CHANGED_PI['ko' if lang == 'ko' else 'en'])
                self.assertEqual(self.invoke(*args), expected)
                with TextIOWrapper(BytesIO(), encoding='cp1252') as stream, redirect_stdout(stream):
                    self.assertEqual(cli.main(args), 0)
                    stream.flush()
                    self.assertEqual(stream.buffer.getvalue(), expected.encode('utf-8'))
                self.assertEqual(self.invoke(*args, '--output', self.file), '')
                self.assertEqual(self.file.read_bytes(), expected.encode('utf-8'))

    def test_change_settings_screens_match_confirmed_text(self):
        self.assertEqual(
            self.invoke('wizard', 'change', '--lang', 'ko'),
            '**[설정 바꾸기]**\n\n'
            '무엇을 바꿀까요?\n\n'
            '1. 작업 권한\n'
            '2. 동시 작업\n'
            '3. 반복 횟수\n'
            '4. 에이전트 프로필 재설정\n'
            '5. 작업 전 브리핑\n'
            '6. 작업 마무리 방식\n'
            '7. 처음부터 다시 설정\n\n'
            '번호로 답해 주세요.\n')
        self.assertEqual(
            self.invoke('wizard', 'change-4', '--lang', 'ko'),
            '**[에이전트 프로필 재설정]**\n\n'
            '어떤 역할을 바꿀까요?\n\n'
            '1. 관제탑\n'
            '2. 라이트 워커\n'
            '3. 헤비 워커\n'
            '4. 라이트 리뷰어\n'
            '5. 헤비 리뷰어\n'
            '6. 단순 탐색기\n\n'
            '번호로 답해 주세요. *(여러 개 선택 가능, 예: `1, 3`)*\n')
        self.assertEqual(
            self.invoke('wizard', 'changed', '--lang', 'ko',
                        '--item', '리뷰어: `claude: opus`, `dsh: deepseek-v4-pro`',
                        '--pi-installed'),
            '**설정을 바꿨습니다.**\n\n'
            '- 리뷰어: `claude: opus`, `dsh: deepseek-v4-pro`\n\n'
            'Pi 스티어링을 설치했습니다. `/reload`를 입력하거나 새 세션을 열어 주세요.\n\n'
            '다음 작업부터 적용됩니다.\n')
        self.assertEqual(
            self.invoke('wizard', 'changed', '--lang', 'ko',
                        '--item', '리뷰어: `claude: opus`'),
            '**설정을 바꿨습니다.**\n\n'
            '- 리뷰어: `claude: opus`\n\n'
            '다음 작업부터 적용됩니다.\n')
        self.invoke('wizard', 'changed', '--lang', 'ko', code=2)
        self.invoke('wizard', 'change', '--lang', 'ko', '--item', 'x', code=2)
        self.assertEqual(
            self.invoke('wizard', '5/6', '--lang', 'ko'),
            '**6/7 작업 전 브리핑**\n\n'
            '작업을 시작하기 전에 계획을 요약해서 보여드릴까요?\n\n'
            '1. 보여주고 바로 시작 (추천)\n'
            '2. 보여주고 확인받은 뒤 시작\n'
            '3. 사용 안 함\n\n'
            '예시:\n\n'
            '**시작하기 전에 이번 작업을 요약하겠습니다.**\n\n'
            '**작업:** 게임 모델링 및 스킬 사용 처리\n\n'
            '**병렬 작업:** 구현 1.1과 1.2는 서로 다른 파일을 고치므로, 각자 분리된 작업 폴더(워크트리)에서 동시에 합니다.\n\n'
            '**리뷰·수정 횟수:** 최대 2번\n\n'
            '**단계**\n\n'
            '1. **구현**\n'
            '   - 1.1 캐릭터 모델링 연결 (`pi: gpt-6.3-astra`)\n'
            '   - 1.2 스킬 사용 처리 (`claude: sonnet`)\n'
            '2. **리뷰:** 1.1과 1.2를 모아서 검토 (`agy: gemini-4-neon`)\n'
            '3. **수정:** 문제가 나오면 구현한 AI가 이어서 수정 (세션 재활용)\n'
            '4. **구현** (`pi: gpt-6.3-astra`)\n'
            '   - 4.1 스킬 효과 연결\n'
            '5. **최종 리뷰:** 전체를 한 번에 검토 (`claude: opus`)\n'
            '6. **최종 수정:** 문제가 나오면 수정 (`pi: gpt-6.3-astra`)\n\n'
            '**특이사항**\n'
            '- Claude는 주간 한도를 확인하며 사용합니다.\n\n'
            '**해당 브리핑은 계획이며, 변수 발생 시 기존 에이전트 프로필을 참고해 조금 수정 진행될 수 있습니다.**\n\n'
            '번호(1, 2, 3)로 답해 주세요.\n')
        self.assertEqual(
            self.invoke('wizard', '5/6', '--lang', 'en'),
            '**6/7 Pre-task briefing**\n\n'
            'Would you like to see a summary of the plan before starting the task?\n\n'
            '1. Show it and start right away (recommended)\n'
            '2. Show it and start after my confirmation\n'
            "3. Don't use\n\n"
            'Example:\n\n'
            "**Before starting, I'll summarize this task.**\n\n"
            '**Task:** Game modeling and skill usage handling\n\n'
            '**Parallel work:** Steps 1.1 and 1.2 edit different files, so they run at the same time '
            'in separate working folders (worktrees).\n\n'
            '**Review and fix rounds:** Up to 2 times\n\n'
            '**Steps**\n\n'
            '1. **Implementation**\n'
            '   - 1.1 Connect character modeling (`pi: gpt-6.3-astra`)\n'
            '   - 1.2 Handle skill usage (`claude: sonnet`)\n'
            '2. **Review:** Review 1.1 and 1.2 together (`agy: gemini-4-neon`)\n'
            '3. **Fix:** If issues come up, the implementing AI fixes them (session reused)\n'
            '4. **Implementation** (`pi: gpt-6.3-astra`)\n'
            '   - 4.1 Connect skill effects\n'
            '5. **Final review:** Review everything at once (`claude: opus`)\n'
            '6. **Final fix:** If issues come up, fix them (`pi: gpt-6.3-astra`)\n\n'
            '**Notes**\n'
            '- Claude is used while checking the weekly quota.\n\n'
            '**This briefing is a plan and may change slightly based on existing agent profiles '
            'if variables come up.**\n\n'
            'Reply with a number (1, 2, 3).\n')

    def test_usage_guide_matches_confirmed_text(self):
        self.mock(cli, '_orche_command_available', return_value=True)
        self.mock(cli, 'scan_cli_models', return_value={
            'claude': ['opus'], 'pi': ['small'], 'agy': ['model-1']})
        base = (
            '**7/7 사용법 안내**\n\n'
            '**설정이 끝났습니다.**\n\n'
            '**시작하기**\n'
            '새 대화에서 `/orche-lite`를 한 번 입력한 뒤 평소처럼 말하면 됩니다. (Codex는 `$orche-lite`)\n'
            '*짧은 수정은 일반 대화에서 바로 요청하는 편이 빠르고 토큰도 적게 듭니다.*\n\n'
            '**자연어 지시 예시**\n'
            '- "로그인에 카카오 계정 추가해 줘. 클로드는 주간 한도 35%까지만 쓰고 나머지는 agy로."\n'
            '- "검색·알림·프로필을 동시에 만들고 다른 회사 AI로 리뷰해 줘. 합치기 전에 보여줘."\n'
            '- 작업 중 방향 수정·진행 확인도 말로 바로 지시할 수 있습니다.\n\n'
            '**설정 변경**\n'
            '`"설정 바꿔줘"`, `"리뷰어 바꿔줘"`, `"브리핑 꺼줘"`, `"도움말"`처럼 말하면 됩니다.\n\n'
            '**핸드오프 (세션 정리)**\n'
            '작업이 끝나면 자동 기록되며, 중간 정리나 일반 작업은 `"세션 정리해줘"` 또는 `/handoff-lite`로 저장합니다. 새 대화에서는 `/orche-lite 이어서 해`로 이어갑니다.\n\n'
            '**터미널 명령**\n'
            '`orche watch`(진행) · `orche usage`(한도) · `orche doctor`(점검)\n')
        self.assertEqual(self.invoke('wizard', 'done', '--lang', 'ko'), base)
        self.assertEqual(
            self.invoke('wizard', 'done', '--lang', 'ko', '--pi-installed'),
            base + '\nPi 스티어링을 켜려면 `/reload`를 입력하거나 새 세션을 열어 주세요.\n')
        help_text = base.replace('**7/7 사용법 안내**', '**사용법 안내**', 1).replace(
            '**설정이 끝났습니다.**\n\n', '', 1)
        self.assertEqual(self.invoke('wizard', 'help', '--lang', 'ko'), help_text)
        self.assertEqual(
            self.invoke('wizard', 'help', '--lang', 'ko', '--pi-installed'),
            help_text + '\nPi 스티어링을 켜려면 `/reload`를 입력하거나 새 세션을 열어 주세요.\n')
        done_en = self.invoke('wizard', 'done', '--lang', 'en')
        prefix = '**7/7 Quick Guide**\n\n**Setup is complete.**\n\n'
        self.assertTrue(done_en.startswith(prefix))
        self.assertEqual(self.invoke('wizard', 'help', '--lang', 'en'),
                         '**Quick Guide**\n\n' + done_en[len(prefix):])
        self.assertNotIn('Setup is complete.', self.invoke('wizard', 'help', '--lang', 'en'))
        self.invoke('wizard', 'done', '--lang', 'ko', '--single', code=2)
        self.invoke('wizard', 'help', '--lang', 'ko', '--item', 'x', code=2)
        self.invoke('wizard', '1', '--lang', 'ko', '--pi-installed', code=2)

    def test_screen_cleanup_and_single_change_variants(self):
        self.onboarding()
        self.mock(cli, 'scan_cli_models', return_value={'claude': ['opus']})
        for step, old_title, new_title in (
                ('1', '**1/7 작업 권한**', '**작업 권한**'),
                ('1-2', '**2/7 작업 마무리 방식**', '**작업 마무리 방식**'),
                ('2', '**3/7 동시 작업**', '**동시 작업**'),
                ('3', '**4/7 반복 횟수**', '**반복 횟수**'),
                ('4-1', '**5/7 모델 선택 · 관제탑 (1/6)**', '**모델 선택 · 관제탑**'),
                ('4-2', '**5/7 모델 선택 · 라이트 워커 (2/6)**', '**모델 선택 · 라이트 워커**'),
                ('4-3', '**5/7 모델 선택 · 헤비 워커 (3/6)**', '**모델 선택 · 헤비 워커**'),
                ('4-4', '**5/7 모델 선택 · 라이트 리뷰어 (4/6)**', '**모델 선택 · 라이트 리뷰어**'),
                ('4-5', '**5/7 모델 선택 · 헤비 리뷰어 (5/6)**', '**모델 선택 · 헤비 리뷰어**'),
                ('4-6', '**5/7 모델 선택 · 단순 탐색기 (6/6)**', '**모델 선택 · 단순 탐색기**'),
                ('4-7', '**선택 · Pi 스티어링**', '**Pi 스티어링**'),
                ('5/6', '**6/7 작업 전 브리핑**', '**작업 전 브리핑**')):
            normal = self.invoke('wizard', step, '--lang', 'ko')
            self.assertIn(old_title, normal)
            single = self.invoke('wizard', step, '--lang', 'ko', '--single')
            self.assertIn(new_title, single)
            self.assertNotIn(old_title, single)
        for step in cli._TIERS:
            text = self.invoke('wizard', step, '--lang', 'ko')
            self.assertIn('\n\n*(안내:', text)
        self.assertNotIn('Gemini CLI는 제외됩니다', self.invoke('wizard', '4-3', '--lang', 'ko'))
        self.assertNotIn('읽기 전용을 지원하는 도구만 표시됩니다',
                         self.invoke('wizard', '4-4', '--lang', 'ko'))
        self.assertNotIn('Gemini CLI is excluded', self.invoke('wizard', '4-3', '--lang', 'en'))
        self.assertNotIn('Only tools that support read-only mode are shown',
                         self.invoke('wizard', '4-4', '--lang', 'en'))
        self.assertIn('\n\n*(Note:', self.invoke('wizard', '4-3', '--lang', 'en'))
        self.assertIn('**라이트 워커**를 고릅니다.', self.invoke(
            'wizard', '4-2', '--lang', 'ko', '--single'))
        self.assertNotIn('다음으로', self.invoke('wizard', '4-2', '--lang', 'ko', '--single'))
        self.assertIn('**단순 탐색기**를 고릅니다.', self.invoke(
            'wizard', '4-6', '--lang', 'ko', '--single'))
        self.assertNotIn('마지막으로', self.invoke('wizard', '4-6', '--lang', 'ko', '--single'))
        self.assertIn('Choose the **light worker**.', self.invoke(
            'wizard', '4-2', '--lang', 'en', '--single'))
        self.assertNotIn('Next,', self.invoke('wizard', '4-3', '--lang', 'en', '--single'))
        self.assertNotIn('Finally,', self.invoke('wizard', '4-6', '--lang', 'en', '--single'))

    def test_briefing_screen_matches_confirmed_template(self):
        content = {
            'task': '게임 모델링 및 스킬 사용 처리',
            'parallel': '구현 1.1과 1.2는 서로 다른 파일을 고치므로, 각자 분리된 작업 폴더(워크트리)에서 동시에 합니다.',
            'rounds': {'max': 2, 'once': False},
            'steps': [
                {'kind': 'impl', 'items': [
                    {'text': '캐릭터 모델링 연결', 'provider': 'pi: gpt-6.3-astra'},
                    {'text': '스킬 사용 처리', 'provider': 'claude: sonnet'}]},
                {'kind': 'review', 'text': '1.1과 1.2를 모아서 검토', 'provider': 'agy: gemini-4-neon'},
                {'kind': 'fix', 'text': '문제가 나오면 구현한 AI가 이어서 수정', 'reuse': True},
                {'kind': 'impl', 'provider': 'pi: gpt-6.3-astra',
                 'items': [{'text': '스킬 효과 연결'}]},
                {'kind': 'final_review', 'text': '전체를 한 번에 검토', 'provider': 'claude: opus'},
                {'kind': 'final_fix', 'text': '문제가 나오면 수정', 'provider': 'pi: gpt-6.3-astra'},
            ],
            'notes': ['Claude는 주간 한도를 확인하며 사용합니다.'],
        }
        self.file.write_text(json.dumps(content, ensure_ascii=False), encoding='utf-8')
        self.assertEqual(
            self.invoke('wizard', 'briefing', '--lang', 'ko', '--input', self.file),
            '**작업 전 요약**\n\n'
            '**작업:** 게임 모델링 및 스킬 사용 처리\n\n'
            '**병렬 작업:** 구현 1.1과 1.2는 서로 다른 파일을 고치므로, 각자 분리된 작업 폴더(워크트리)에서 동시에 합니다.\n\n'
            '**리뷰·수정 횟수:** 최대 2번\n\n'
            '**단계**\n\n'
            '1. **구현**\n'
            '   - 1.1 캐릭터 모델링 연결 (`pi: gpt-6.3-astra`)\n'
            '   - 1.2 스킬 사용 처리 (`claude: sonnet`)\n'
            '2. **리뷰:** 1.1과 1.2를 모아서 검토 (`agy: gemini-4-neon`)\n'
            '3. **수정:** 문제가 나오면 구현한 AI가 이어서 수정 (세션 재활용)\n'
            '4. **구현** (`pi: gpt-6.3-astra`)\n'
            '   - 4.1 스킬 효과 연결\n'
            '5. **최종 리뷰:** 전체를 한 번에 검토 (`claude: opus`)\n'
            '6. **최종 수정:** 문제가 나오면 수정 (`pi: gpt-6.3-astra`)\n\n'
            '**특이사항**\n'
            '- Claude는 주간 한도를 확인하며 사용합니다.\n\n'
            '*상황에 따라 저장된 프로필 범위 안에서 일부 조정될 수 있습니다.*\n')
        content['notes'] = []
        content['rounds'] = {'max': 3, 'once': True}
        content['steps'] = [{'kind': 'check', 'text': '결과 확인'}]
        self.file.write_text(json.dumps(content, ensure_ascii=False), encoding='utf-8')
        output = self.invoke('wizard', 'briefing', '--lang', 'ko', '--input', self.file)
        self.assertIn('**리뷰·수정 횟수:** 최대 3번 (이번 작업만)\n\n', output)
        self.assertIn('1. **확인:** 결과 확인 (관제탑)\n\n*상황에 따라 저장된 프로필', output)
        self.assertNotIn('특이사항', output)
        content['rounds'] = 'until-pass'
        content['steps'] = [{'kind': 'impl', 'provider': 'pi: gpt-6.3-astra',
                             'items': [{'text': '작업'}]}]
        self.file.write_text(json.dumps(content, ensure_ascii=False), encoding='utf-8')
        output = self.invoke('wizard', 'briefing', '--lang', 'en', '--input', self.file)
        self.assertTrue(output.startswith('**Pre-task summary**\n\n'))
        self.assertTrue(output.endswith('\n\n*Details may adjust within your saved profiles if conditions change.*\n'))
        self.assertIn('**Review and fix rounds:** Until it passes\n\n', output)
        self.assertIn('1. **Implementation** (`pi: gpt-6.3-astra`)\n   - 1.1 작업\n', output)
        for lang, label, steps in [('ko', '마무리', '단계'), ('en', 'Finish', 'Steps')]:
            args = ('wizard', 'briefing', '--lang', lang, '--input', self.file)
            self.file.write_text(json.dumps(content), encoding='utf-8')
            legacy = self.invoke(*args)
            self.assertNotIn(f'**{label}:**', legacy)
            self.file.write_text(json.dumps(dict(content, followup=False)), encoding='utf-8')
            self.assertEqual(self.invoke(*args), legacy)
            self.file.write_text(json.dumps(dict(content, finish='apply only')), encoding='utf-8')
            heading = f'**{steps}**'
            self.assertEqual(self.invoke(*args), legacy.replace(heading, f'**{label}:** apply only\n\n{heading}'))
        for bad in ({}, {'task': 't'}, {**content, 'finish': 1}, {**content, 'notes': ['x'] * 6},
                    {**content, 'steps': [{'kind': 'other', 'text': 'x'}]},
                    {**content, 'steps': [{'kind': 'check', 'text': 'x', 'provider': 'p'}]},
                    {**content, 'rounds': 0}):
            self.file.write_text(json.dumps(bad, ensure_ascii=False), encoding='utf-8')
            self.invoke('wizard', 'briefing', '--lang', 'ko', '--input', self.file, code=2)
        self.invoke('wizard', 'briefing', '--lang', 'ko', code=2)
        self.invoke('wizard', '5/6', '--lang', 'ko', '--input', self.file, code=2)

    def test_briefing_modes_and_execution_gate(self):
        config = self.onboarding()
        self.file.write_text(json.dumps(dict(task='t', parallel='no', rounds='none', steps=[
            dict(kind='explore', text='lookup', provider='p'), dict(kind='debate', text='discuss')
        ])), encoding='utf-8')
        wizard = ['wizard', 'briefing', '--input', self.file]
        ask = ['ask', 'p', 'q']
        dispatch = self.mock(cli, 'cmd_ask', return_value=0)
        self.mock(cli, 'cmd_debate', return_value=0)
        for mode in (None, 'off', 'show', 'confirm'):
            settings = {} if mode is None else {'briefing': mode}
            cli.atomic_write_json(config, {'settings': settings})
            if mode in ('show', 'confirm'):
                self.invoke(*ask, code=2)
                self.assertIn('NEXT:', self.error)
                self.assertEqual('wait for user approval' in self.error, mode == 'confirm')
                self.invoke(*ask, '--brief-id', 'unknown', code=2)
                self.invoke(*ask, '--brief-id', 'skip')
            else:
                self.invoke(*ask)
        self.assertEqual(dispatch.call_count, 4)
        for lang, explore, debate, none, prompt in (
                ('ko', '조사', '토론', '리뷰 없음', '이대로 진행할까요?'),
                ('en', 'Exploration', 'Debate', 'No review', 'Proceed with this plan?')):
            with self.subTest(lang=lang):
                show = self.invoke(*wizard, '--lang', lang, '--mode', 'show')
                self.assertIn(f'1. **{explore}:** lookup (`p`)\n2. **{debate}:** discuss', show)
                self.assertIn(none, show)
                expected = show + '\n' + prompt + '\n'
                self.assertEqual(self.invoke(*wizard, '--lang', lang, '--mode', 'confirm'), expected)
                self.assertEqual(self.invoke(*wizard, '--lang', lang, '--brief-id', 'plan'), expected)
        self.invoke(*ask, '--brief-id', 'plan')
        self.invoke('debate', 'a,b', 'q', '--brief-id', 'plan')
        os.chdir(config.parent)
        self.invoke(*ask, '--brief-id', 'plan', code=2)

    def prepare_briefing(self, mode='show'):
        config = self.onboarding()
        cli.atomic_write_json(config, {'settings': {'briefing': mode}})
        self.briefings = config.parent / 'briefings.json'
        source = self.root / 'briefing.json'
        cli.atomic_write_json(source, dict(task='t', parallel='no', rounds='none',
                                           steps=[dict(kind='check', text='verify')]))
        self.wizard = ['wizard', 'briefing', '--input', source, '--brief-id', 'plan']
        self.invoke(*self.wizard)

    def briefing_records(self):
        return json.loads(self.briefings.read_text(encoding='utf-8'))

    def test_new_starts_require_followup_unless_planned_or_rendered_again(self):
        self.prepare_briefing()
        commands = [self.run_args, ['parallel', self.file, self.state], self.batch_args]
        for mode in ('show', 'confirm'):
            cli.atomic_write_json(self.briefings.with_name('profiles.json'), {'settings': {'briefing': mode}})
            for command in commands:
                with self.subTest(mode=mode, command=command[0]):
                    self.invoke(*self.wizard)
                    self.assertNotIn('used', self.briefing_records()['plan'])
                    args = [*command, '--brief-id', 'plan']
                    with patch.object(cli, 'invoke', side_effect=SystemExit(0)) as start:
                        self.invoke(*args)
                        self.assertTrue(self.briefing_records()['plan']['used'])
                        self.invoke(*args, code=2)
                        self.assertIn('NEXT: Render a short follow-up briefing', self.error)
                        self.assertIn('"followup": true', self.error)
                        self.assertIn('--planned', self.error)
                        self.assertEqual('wait for user approval' in self.error, mode == 'confirm')
                        self.invoke(*args, '--planned')
                        self.invoke(*args, code=2)
                        self.assertEqual(start.call_count, 2)

    def test_exempt_commands_leave_fresh_and_used_briefings_unchanged(self):
        self.prepare_briefing('confirm')
        resume = self.root / 'resume.json'
        cli.atomic_write_json(resume, {})
        commands = [('run', self.file, resume), (*self.run_args, '-n'),
                    ('ask', 'p', 'q'), ('debate', 'a,b', 'q')]
        self.mock(cli, 'invoke', return_value=0)
        for used in (False, True):
            before = self.briefing_records()
            self.assertEqual(bool(before['plan'].get('used')), used)
            for command in commands:
                with self.subTest(command=command[0], used=used):
                    self.invoke(*command, '--brief-id', 'plan')
                    self.assertEqual(self.briefing_records(), before)
            self.invoke(*self.run_args, '--brief-id', 'skip')
            self.assertEqual(self.briefing_records(), before)
            if not used:
                self.invoke(*self.run_args, '--brief-id', 'plan')

    def test_rejected_plan_does_not_use_briefing(self):
        self.prepare_briefing()
        cli.atomic_write_json(self.file, {'cwd': str(self.root), 'steps': []})
        spawn = self.mock(cli.detach, 'detached_popen')
        for flags in ((), ('--detach',)):
            with self.subTest(flags=flags):
                self.invoke(*self.run_args, '--brief-id', 'plan', *flags, code=2)
                self.assertIn('plan requires non-empty steps[]', self.error)
                self.assertNotIn('used', self.briefing_records()['plan'])
        spawn.assert_not_called()

    def test_legacy_briefing_allows_one_detached_start(self):
        config = self.onboarding()
        cli.atomic_write_json(config, {'settings': {'briefing': 'show'}})
        self.briefings = config.parent / 'briefings.json'
        cli.atomic_write_json(self.briefings, {'plan': dict(cwd=os.path.normcase(os.getcwd()),
                              mode='show', created_at=time.time(), digest='legacy')})
        start = self.mock(cli.detach, 'cmd_detach', return_value=0)
        self.invoke(*self.run_args, '--brief-id', 'plan', '-d')
        self.assertTrue(self.briefing_records()['plan']['used'])
        self.invoke(*self.batch_args, '--brief-id', 'plan', '-d', code=2)
        self.assertIn('NEXT: Render a short follow-up briefing', self.error)
        start.assert_called_once()

    def test_simultaneous_starts_share_one_first_use(self):
        self.prepare_briefing()
        ready = Barrier(2, timeout=10)

        def start(state):
            args = Namespace(cmd='run', state=state, brief_id='plan', planned=False,
                             detach=False, func=lambda _: 'started')
            ready.wait()
            try:
                return cli._dispatch(args)
            except ValueError as exc:
                self.assertIn('NEXT: Render a short follow-up briefing', str(exc))
                return 'blocked'

        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(start, (self.state, self.root / 'other.json')))
        self.assertCountEqual(results, ['started', 'blocked'])
        self.assertTrue(self.briefing_records()['plan']['used'])

    def test_pre_dispatch_pending_and_exemptions(self):
        config = self.onboarding()
        cli.atomic_write_json(config, {'permissions': 'auto', 'settings': {
            'briefing': 'show', 'fix_cycles': 'until-pass', 'debate_rounds': 5}})
        self.assertIn('Permissions: auto\nFinish: ask\nFix cycles: until-pass\nDebate rounds: 5\n', self.invoke('profiles'))
        pending = config.parent / 'setup-pending.json'
        cli.atomic_write_json(pending, {})
        dispatch = self.mock(cli, 'invoke', return_value=0)
        detach = self.mock(cli.detach, 'cmd_detach')
        commands = [('ask', 'p', 'q'), ('debate', 'a,b', 'q'), (*self.run_args, '-d'),
                    ('parallel', self.file, self.state), (*self.batch_args,),
                    ('launch', '--run-id', 'r', '--provider', 'p', '--title', 't', '--brief-file', self.file)]
        for command in commands:
            self.invoke(*command, '--brief-id', 'skip', code=2)
            self.assertIn('Setup pending', self.error)
        dispatch.assert_not_called()
        detach.assert_not_called()
        self.invoke(*self.run_args, '-n')
        with patch.dict(os.environ, LITEORCHE_WORKER='1'):
            self.invoke(*commands[0])
        self.state.write_text('{}')
        for command in commands[2:5]:
            self.invoke(*command)
        self.assertEqual(dispatch.call_count, 5)
        pending.unlink()
        self.state.unlink()
        for command in commands:
            self.invoke(*command, code=2)
            self.assertIn('wizard briefing', self.error)
        result = json.loads(self.invoke(*self.run_args, '-d', '--json', code=2))
        self.assertIn('NEXT:', result['error']['message'])

    def test_finish_setting_and_profiles(self):
        config = self.onboarding()
        self.invoke('init', '--permissions', 'ask')
        self.assertIn('Permissions: ask\nFinish: ask\n', self.invoke('profiles'))
        for mode in ('local', 'commit', 'merge', 'ask'):
            cli.atomic_write_json(config, {'permissions': 'ask', 'settings': {'finish': mode}})
            self.assertIn(f'Permissions: ask\nFinish: {mode}\n', self.invoke('profiles'))
        cli.atomic_write_json(config, {'settings': {'finish': 'push'}})
        self.invoke('profiles', code=2)
        self.assertIn('settings.finish', self.error)

    def test_briefing_setting_init_set_and_profiles(self):
        config = self.onboarding()
        self.invoke('init', '--permissions', 'bypass')
        self.assertEqual(self.invoke('profiles').splitlines()[-1], 'Briefing: show')
        self.invoke('init', '--briefing', 'invalid', code=2)
        self.assertIn('--briefing', self.error)
        self.invoke('init', '--briefing', 'confirm')
        self.assertEqual(json.loads(config.read_text())['settings'], {'briefing': 'confirm'})
        self.assertEqual(self.invoke('profiles').splitlines()[-1], 'Briefing: confirm')
        for choice in ('show', 'confirm', 'off'):
            with self.subTest(choice=choice):
                output = self.invoke('set', '--briefing', choice, '--lang', 'ko')
                self.assertEqual(output, '**설정을 바꿨습니다.**\n\n'
                                         f'- 작업 전 브리핑: `{choice}`\n\n'
                                         '다음 작업부터 적용됩니다.\n')
                self.assertEqual(json.loads(config.read_text())['settings']['briefing'], choice)
        self.assertEqual(self.invoke('profiles').splitlines()[-1], 'Briefing: off')

    def test_set_saves_changes_preserving_rest_and_shows_result(self):
        config = self.onboarding()
        config.parent.mkdir(parents=True, exist_ok=True)
        config.write_text(json.dumps({
            'profiles': {'claude': {'provider': 'claude', 'model': 'opus'}},
            'permissions': 'auto',
            'settings': {'parallel': 'prefer', 'budget': {'providers': {}}},
            'roles': {'planner': [{'provider': 'claude', 'model': 'opus'}],
                      'review': [{'provider': 'codex', 'model': 'old'}]},
        }), encoding='utf-8')
        output = self.invoke('set', '--role', 'review=claude:opus,dsh:deepseek-v4-pro',
                             '--parallel', 'off', '--lang', 'ko')
        self.assertEqual(
            output,
            '**설정을 바꿨습니다.**\n\n'
            '- 동시 작업: `off`\n'
            '- 라이트 리뷰어: `claude: opus`, `dsh: deepseek-v4-pro`\n\n'
            '다음 작업부터 적용됩니다.\n')
        saved = json.loads(config.read_text(encoding='utf-8'))
        self.assertEqual(saved['permissions'], 'auto')
        self.assertEqual(saved['profiles'], {'claude': {'provider': 'claude', 'model': 'opus'}})
        self.assertEqual(saved['settings'], {'parallel': 'off', 'budget': {'providers': {}}, 'language': 'ko'})
        self.assertEqual(saved['roles'], {
            'planner': [{'provider': 'claude', 'model': 'opus'}],
            'heavy_review': [{'provider': 'codex', 'model': 'old'}],
            'review': [{'provider': 'claude', 'model': 'opus'},
                       {'provider': 'dsh', 'model': 'deepseek-v4-pro'}]})
        output = self.invoke('set', '--permissions', 'bypass', '--fix-cycles', '3',
                             '--lang', 'ko')
        self.assertEqual(
            output,
            '**설정을 바꿨습니다.**\n\n'
            '- 작업 권한: `bypass`\n'
            '- 반복 횟수: `fix_cycles: 3`\n\n'
            '다음 작업부터 적용됩니다.\n')
        saved = json.loads(config.read_text(encoding='utf-8'))
        self.assertEqual(saved['permissions'], 'bypass')
        self.assertEqual(saved['settings']['fix_cycles'], 3)
        self.assertEqual(saved['settings']['parallel'], 'off')
        self.invoke('set', code=2)
        self.invoke('set', '--role', 'unknown=claude:opus', code=2)
        self.invoke('set', '--role', 'review=opus', code=2)

    def test_set_pi_install_adds_pi_line_only_when_installed_now(self):
        config = self.onboarding()
        pi_home = self.root / 'pi'
        with patch.dict(os.environ, PI_CODING_AGENT_DIR=str(pi_home)):
            output = self.invoke('set', '--role', 'review=claude:opus',
                                 '--pi-wake', 'install', '--lang', 'ko')
            self.assertEqual(
                output,
                '**설정을 바꿨습니다.**\n\n'
                '- 라이트 리뷰어: `claude: opus`\n\n'
                'Pi 스티어링을 설치했습니다. `/reload`를 입력하거나 새 세션을 열어 주세요.\n\n'
                '다음 작업부터 적용됩니다.\n')
            self.assertTrue((pi_home / 'extensions' / 'orche-lite-wake.ts').is_file())
            output = self.invoke('set', '--role', 'review=codex:gpt', '--lang', 'ko')
            self.assertEqual(
                output,
                '**설정을 바꿨습니다.**\n\n'
                '- 라이트 리뷰어: `codex: gpt`\n\n'
                '다음 작업부터 적용됩니다.\n')
        self.assertEqual(json.loads(config.read_text(encoding='utf-8'))['roles']['review'],
                         [{'provider': 'codex', 'model': 'gpt'}])

    def test_wizard_done_uses_long_commands_when_orche_missing(self):
        self.onboarding()
        os.environ['SHELL'] = '/bin/zsh'
        self.mock(cli, 'detect_cli', return_value=None)
        for lang in ('ko', 'en'):
            output = self.invoke('wizard', 'done', '--lang', lang)
            for sub in ('watch', 'usage', 'doctor'):
                self.assertIn(cli._long_command(sub), output)
                self.assertNotIn('orche ' + sub, output)
            self.assertIn('/orche-lite', output)

    def test_orche_launcher_created_on_init(self):
        config = self.onboarding()
        os.environ['SHELL'] = '/bin/zsh'
        self.mock(cli, 'detect_cli', return_value=None)
        self.invoke('init', '--permissions', 'bypass', '--dry-run')
        self.assertFalse((self.root / '.local').exists())
        self.assertFalse((self.root / '.zshrc').exists())
        self.invoke('init', '--permissions', 'bypass')
        wrapper = self.root / '.local' / 'bin' / 'orche'
        text = wrapper.read_text(encoding='utf-8')
        self.assertIn(cli.WRAPPER_MARKER, text)
        self.assertIn(str(cli._helper_path()), text)
        self.assertTrue(os.access(wrapper, os.X_OK))
        self.assertEqual((self.root / '.zshrc').read_text(encoding='utf-8').splitlines(),
                         [cli.PATH_LINE])
        self.invoke('init', '--permissions', 'bypass')
        self.assertEqual((self.root / '.zshrc').read_text(encoding='utf-8').splitlines(),
                         [cli.PATH_LINE])
        self.assertTrue(cli._orche_command_available())

    def test_orche_launcher_uses_existing_user_path_folder(self):
        self.onboarding()
        os.environ['SHELL'] = '/bin/zsh'
        self.mock(cli, 'detect_cli', return_value=None)
        bin_dir = self.root / 'bin'
        bin_dir.mkdir()
        os.environ['PATH'] = str(bin_dir)
        self.assertTrue(cli.ensure_orche_command())
        self.assertTrue((bin_dir / 'orche').is_file())
        self.assertFalse((self.root / '.zshrc').exists())
        self.assertFalse((self.root / '.local' / 'bin' / 'orche').exists())

    def test_orche_launcher_never_overwrites_other_orche(self):
        self.onboarding()
        os.environ['SHELL'] = '/bin/zsh'
        self.mock(cli, 'detect_cli', return_value=None)
        wrapper = self.root / '.local' / 'bin' / 'orche'
        wrapper.parent.mkdir(parents=True)
        wrapper.write_text('#!/bin/sh\necho other\n', encoding='utf-8')
        self.assertFalse(cli.ensure_orche_command())
        self.assertEqual(wrapper.read_text(encoding='utf-8'), '#!/bin/sh\necho other\n')
        self.assertFalse((self.root / '.zshrc').exists())
        other = self.root / 'other-orche'
        other.write_text('#!/bin/sh\n', encoding='utf-8')
        self.mock(cli, 'detect_cli', return_value=str(other))
        self.assertTrue(cli.ensure_orche_command())
        self.assertTrue(cli._orche_command_available())

    def test_orche_launcher_failure_falls_back_to_long_commands(self):
        self.onboarding()
        os.environ['SHELL'] = '/bin/zsh'
        self.mock(cli, 'detect_cli', return_value=None)
        (self.root / '.zshrc').mkdir()
        self.assertFalse(cli.ensure_orche_command())
        self.assertFalse(cli._orche_command_available())
        output = self.invoke('wizard', 'done', '--lang', 'ko')
        self.assertIn(cli._long_command('watch'), output)
        self.assertNotIn('orche watch', output)

    def test_windows_orche_launcher(self):
        self.onboarding()
        local = self.root / 'AppData' / 'Local'
        apps = local / 'Microsoft' / 'WindowsApps'
        apps.mkdir(parents=True)
        with patch.dict(os.environ, LOCALAPPDATA=str(local), USERPROFILE=str(self.root),
                        PATH=str(apps)):
            self.mock(cli, 'detect_cli', return_value=None)
            self.mock(cli, '_is_windows', return_value=True)
            self.mock(cli, '_helper_path', return_value=self.root / 'skills' / 'orche_helper.py')
            self.assertTrue(cli.ensure_orche_command())
            cmd = apps / 'orche.cmd'
            text = cmd.read_text(encoding='utf-8')
            self.assertIn(cli.WRAPPER_MARKER, text)
            self.assertIn('"python"', text)
            self.assertIn(r'%USERPROFILE%\skills\orche_helper.py', text)
            self.assertIn('%*', text)
            self.assertTrue(cli.ensure_orche_command())

    def test_windows_launcher_uses_ascii_for_unicode_profile(self):
        profile = self.root / '사용자 이름'
        helper = profile / 'skills' / 'orche_helper.py'
        wrapper = self.root / 'orche.cmd'
        with patch.dict(os.environ, USERPROFILE=str(profile)), patch.object(cli, '_helper_path', return_value=helper):
            self.assertTrue(cli._write_wrapper(wrapper, True))
            self.assertIn(r'"%USERPROFILE%\skills\orche_helper.py"', wrapper.read_text(encoding='ascii'))
        with patch.object(cli, '_helper_path', return_value=self.root / '다른 위치' / 'orche_helper.py'):
            fallback = self.root / 'other.cmd'
            self.assertFalse(cli._write_wrapper(fallback, True))
            self.assertFalse(fallback.exists())

    def test_pi_steering_screen_without_model_scan(self):
        self.mock(cli, 'scan_cli_models', side_effect=AssertionError)
        self.assertEqual(self.invoke('wizard', '4-7', '--lang', 'ko'),
                         '**선택 · Pi 스티어링**\n\n'
                         '작업 중 Pi에게 명령을 내릴 수 있는 스티어링 기능을 설치하시겠습니까?\n\n'
                         '1. 설치 (추천)\n2. 설치 안 함\n\n번호(1, 2)로 답해 주세요.\n')
        self.assertEqual(self.invoke('wizard', '4-7', '--lang', 'en'),
                         '**Optional · Pi steering**\n\n'
                         'Would you like to install the steering feature that lets you give Pi instructions '
                         'while it is working?\n\n1. Install (recommended)\n2. Do not install\n\n'
                         'Reply with a number (1, 2).\n')
        self.invoke('wizard', '4-7', '--model', 'pi:small', code=2)
        self.assertIn('--model is only valid', self.error)

    def fake_tools(self, names, script):
        source = self.root / 'probe.py'
        source.write_text('import json, os, sys, time\nname, *args = sys.argv[1:]\n' + script)
        tools = {}
        for name in names.split():
            if os.name == 'nt':
                path = self.root / (name + '.cmd')
                path.write_text(f'@"{sys.executable}" "{source}" {name} %*\n')
            else:
                path = self.root / name
                path.write_text(f'#!/bin/sh\nexec "{sys.executable}" "{source}" {name} "$@"\n')
                path.chmod(0o755)
            tools[name] = str(path)
        self.mock(cli, 'detect_cli', side_effect=tools.get)

    def test_models_protocols(self):
        self.fake_tools('claude codex pi agy dsh gemini grok aider amp', '''
if name == 'claude':
    assert args == ['-p', '--input-format', 'stream-json', '--output-format', 'stream-json', '--verbose']
    msg = json.loads(input())
    assert msg['type'] == 'control_request' and msg['request'] == {'subtype': 'initialize'}
    models = [{'value': v, 'resolvedModel': 'same'} for v in ('default', 'custom')]
    print(json.dumps({'type': 'control_response', 'response': {'request_id': msg['request_id'],
          'response': {'models': models}}}), flush=True)
    time.sleep(60)
elif name in ('dsh', 'gemini'):
    assert args == (['--profile', 'acp'] if name == 'dsh' else ['--acp'])
    for method in ('initialize', 'session/new'):
        msg = json.loads(input())
        assert msg['method'] == method and msg['jsonrpc'] == '2.0'
        reply = {'id': msg['id'], 'jsonrpc': '2.0'}
        if method == 'initialize':
            assert msg['params'] == {'protocolVersion': 1, 'clientCapabilities': {}}
            reply['result'] = {'protocolVersion': 1}
        elif name == 'gemini':
            reply['error'] = {'code': -32000, 'message': 'Authentication required'}
        else:
            assert os.path.samefile(msg['params']['cwd'], '.') and not msg['params']['mcpServers']
            options = [{'group': 'g', 'options': [{'value': json.dumps(['provider', 'nested'])}]}]
            reply['result'] = {'configOptions': [{'category': 'model', 'options': options}],
                               'models': {'availableModels': [{'modelId': 'legacy'}]}}
        print(json.dumps(reply), flush=True)
elif name == 'codex':
    assert args == ['debug', 'models']
    print(json.dumps({'models': [{'slug': x, 'visibility': x} for x in ('list', 'hidden')]}))
elif name == 'pi':
    assert args == ['--list-models']
    print('provider model context')
    for i in range(40): print('vendor', i, '1k')
elif name == 'agy':
    print('Fetching...\\nModel ID\\nmodel-1\\tInfo')
elif name == 'aider':
    assert args == ['--list-models', '/']
    print('- vendor/chat')
elif name == 'amp':
    print(json.dumps({'models': [{'id': 'vendor/id'}]}))
elif name == 'grok':
    print('Available models:\\n  * current (default)\\n  - other')
''')
        self.assertEqual(cli.scan_cli_models(self.root), {
            'claude': ['same'], 'codex': ['list'], 'agy': ['model-1'],
            'pi': [f'vendor/{i}' for i in range(40)], 'dsh': ['nested', 'legacy'],
            'gemini': 'Authentication required', 'aider': ['vendor/chat'],
            'amp': ['vendor/id'], 'grok': ['current', 'other']})

    def test_remaining_acp_commands_and_text_failures(self):
        self.fake_tools('opencode kimi goose vibe vibe-acp copilot qwen cline agy', '''
if name == 'agy':
    print('No models available')
    sys.exit()
if name in ('copilot', 'qwen', 'cline'):
    assert args == ['--acp']
    input()
    print('Not signed in')
    sys.exit()
assert args == ([] if name == 'vibe-acp' else ['acp'])
for method in ('initialize', 'session/new'):
    msg = json.loads(input())
    assert msg['method'] == method
    result = {} if method == 'initialize' else {'models': {'availableModels': [{'modelId': name}]}}
    print(json.dumps({'id': msg['id'], 'jsonrpc': '2.0', 'result': result}), flush=True)
''')
        self.assertEqual(cli.scan_cli_models(self.root), {
            'opencode': ['opencode'], 'kimi': ['kimi'], 'goose': ['goose'], 'vibe': ['vibe-acp'],
            'copilot': 'Authentication required', 'qwen': 'Authentication required',
            'cline': 'Authentication required', 'agy': 'empty model list'})

    def test_models_fallback_and_failures(self):
        self.fake_tools('pi agy codex vibe', '''
if name == 'pi':
    print('Authentication required', file=sys.stderr, flush=True)
    time.sleep(60)
if name == 'codex': sys.exit(1)
''')
        self.mock(Path, 'home', return_value=self.root)
        home = self.root / '.codex'
        home.mkdir()
        (home / 'config.toml').write_text('model = "configured"\n')
        entries = [{'slug': str(i)} for i in range(35)]
        (home / 'models_cache.json').write_text(json.dumps({'models': entries}))
        with patch.object(cli.model_scan, 'TIMEOUT', 1):
            output = self.invoke('models')
        self.assertIn('codex: configured, ' + ', '.join(str(i) for i in range(35)), output)
        self.assertEqual(cli.model_scan.TIMEOUT, 15)
        self.assertIn('pi: unavailable (timed out)', output)
        self.assertIn('agy: unavailable (empty model list)', output)
        self.assertIn('vibe: unavailable (no listing method', output)

    def test_all_tools_in_every_role_and_wizard_failures(self):
        self.onboarding()
        tools = [*cli.profiles.AUTH_HINTS, *cli.profiles.EXTRA_CLI_CANDIDATES]
        results = {name: ['picked'] for name in tools}
        results.update({'failed': 'Authentication required', 'codex-auto-review': ['picked']})
        results['codex'].append('codex-auto-review')
        self.mock(cli, 'scan_cli_models', return_value=results)
        for step in cli._TIERS:
            text = self.invoke('wizard', step, '--all-tools')
            self.assertNotIn('unavailable', text)
            self.assertIn('- failed:', text)
            self.assertNotIn('"retry"', text)
            self.assertNotIn('"다시 확인"', text)
            self.assertNotIn('- failed:', self.invoke('wizard', step))
            for name in tools:
                self.assertIn(f'`{name}`', text)
                self.assertIn(f'`{name}: picked`', self.invoke('wizard', step, '--tool', name))
        text = self.invoke('wizard', '4-4')
        self.assertNotIn('picked', text)
        self.assertNotIn('(추천)', text)
        for invalid in (['--model', 'codex-auto-review:picked'],
                        ['--model', 'codex:codex-auto-review'],
                        ['--model', 'claude:old']):
            self.invoke('wizard', '4-4', *invalid, code=2)
            self.assertIn('Unknown --model TOOL:MODEL', self.error)
        self.mock(cli, 'scan_cli_models', return_value={'failed': 'Authentication required'})
        text = self.invoke('wizard', '4-2', '--lang', 'en')
        self.assertTrue(text.startswith('No available models were found.\n\n1. ' + cli.manual_prompt('en')))
        self.assertIn("- failed: Couldn't verify sign-in.", text)
        self.assertNotIn('"retry"', text)
        self.assertIn('failed: unavailable (Authentication required)', self.invoke('models'))

    def test_wizard_model_list_is_generated_with_latest_per_kind(self):
        self.mock(cli, 'scan_cli_models', return_value={
            'agy': ['gemini-4-neon-high', 'gemini-4-neon-xhigh', 'gemini-4-neon-medium',
                    'gemini-4-neon-low', 'gemini-4-carbon-high', 'gemini-4-carbon-low',
                    'claude-opus-5-5-low', 'claude-opus-5-5-high',
                    'gemini-pro-orchestrator', 'gemini-pro-orchestrator-neon'],
            'codex': ['gpt-6.3-astra', 'gpt-6.2-astra', 'gpt-6.2-sol', 'gpt-6.1-terra',
                      'gpt-6-astra', 'gpt-6-sol', 'gpt-6-luna', 'gpt-5.6-luna']})
        output = self.invoke('wizard', '4-3', '--lang', 'ko',
                             '--model', 'agy:gemini-4-neon-xhigh')
        self.assertEqual(
            output,
            '**5/7 모델 선택 · 헤비 워커 (3/6)**\n\n'
            '다음으로 **헤비 워커**를 고릅니다. 복잡한 기능 구현과 높은 수준의 판단이 필요한 고난도 작업을 맡는 역할입니다. '
            '**추론 능력이 뛰어난 상위 모델**을 추천합니다.\n\n'
            '*(안내: 고른 모델들은 고정 순위가 아닌 **후보 목록**으로 등록되며, 추론 레벨과 모델은 '
            '작업 난이도와 남은 한도를 보고 관제탑이 알아서 배정합니다. 매번 프롬프트로 직접 지정해 '
            '주면 그게 최우선순위입니다. 예: "이번에는 사용량 조절해서 Claude Sonnet 위주로 해 줘")*\n\n'
            '1. `agy: gemini-4-neon`\n'
            '2. `agy: gemini-4-carbon`\n'
            '3. `agy: claude-opus-5-5`\n'
            '4. `codex: gpt-6.3-astra`\n'
            '5. **전체 보기**\n'
            '6. **직접 입력** — 리스트에 없는 다른 모델을 적어 주세요. *(예시: "muse의 muse spark로 해줘.")*\n\n'
            '번호로 답해 주세요. *(여러 개 선택 가능, 예: `1, 2, 4`)*\n')
        full = self.invoke('wizard', '4-3', '--tool', 'agy')
        for model in ('gemini-4-neon', 'gemini-pro-orchestrator', 'gemini-pro-orchestrator-neon'):
            self.assertIn(f'`agy: {model}`', full)
        for old in ('gpt-6.2-astra', 'gpt-6-astra', 'gpt-5.6-luna', 'gemini-4-neon-high'):
            self.assertNotIn(old, output)
        self.assertNotIn('(추천)', self.invoke('wizard', '4-2', '--lang', 'ko'))
        self.assertIn('1. `codex: gpt-6.3-astra`\n', self.invoke('wizard', '4-2', '--lang', 'ko'))
        self.invoke('wizard', '4-2', '--model', 'codex:gpt-6.2-astra', code=2)
        self.assertIn('Unknown --model TOOL:MODEL', self.error)

    def test_full_view_retains_distinct_variants_and_sizes(self):
        models = ['qwen3-coder-480b', 'qwen3-max', 'qwen3-32b', 'qwen3-8b',
                  'grok-4', 'grok-4-fast', 'grok-code-fast-1']
        self.mock(cli, 'scan_cli_models', return_value={'pi': ['vendor/' + m for m in models]})
        self.assertIn('`pi/vendor`', self.invoke('wizard', '4-2', '--all-tools'))
        full = self.invoke('wizard', '4-2', '--tool', 'pi/vendor')
        for model in models:
            self.assertIn(f'`pi: vendor/{model}`', full)
        self.assertEqual(cli.model_scan._model_version('qwen3-coder-480b'), (3,))
        short = self.invoke('wizard', '4-2')
        self.assertEqual(short.count('`pi: vendor/qwen'), 1)
        self.assertIn('`pi: vendor/grok-4`', short)

    def test_alias_version_date_and_reasoning_normalization(self):
        models = ['opus', 'claude-opus-5-5-20261231', 'claude-opus-5-5-high',
                  'claude-opus-5-4-2027-01-02', 'claude-opus-5-5-fast',
                  'gpt-6.3-astra', 'gpt-6.10-astra', 'gpt-6.10-astra-20260101']
        self.assertEqual(cli.model_scan.latest_models(models),
                         ['claude-opus-5-5', 'claude-opus-5-5-fast', 'gpt-6.10-astra'])

    def test_claude_resolved_models_preserve_latest_versions(self):
        models = [
            {'value': 'default', 'resolvedModel': 'claude-sonnet-5-6'},
            {'value': 'opus', 'resolvedModel': 'claude-opus-5-6'},
            {'value': 'sonnet', 'resolvedModel': 'claude-sonnet-5-6'},
            {'value': 'fable', 'resolvedModel': 'claude-fable-5-2'},
            {'value': 'haiku', 'resolvedModel': 'claude-haiku-5-5'},
            {'value': 'claude-opus-5-5', 'resolvedModel': 'claude-opus-5-5'},
            {'value': 'claude-sonnet-5-5', 'resolvedModel': 'claude-sonnet-5-5'},
            {'value': 'claude-haiku-4-5-20251001', 'resolvedModel': 'claude-haiku-4-5-20251001'},
        ]
        reply = {'type': 'control_response', 'response': {
            'request_id': 'm', 'response': {'models': models}}}
        proc = SimpleNamespace(stdin=StringIO(),
                               stdout=StringIO(json.dumps(reply) + '\n'))
        scanned = cli.model_scan._interactive('claude', proc, '/tmp')
        self.assertEqual(scanned, ['claude-opus-5-6', 'claude-sonnet-5-6', 'claude-fable-5-2',
                                   'claude-haiku-5-5', 'claude-opus-5-5', 'claude-sonnet-5-5',
                                   'claude-haiku-4-5-20251001'])
        self.assertEqual(len(scanned), len(set(scanned)))
        latest = cli.model_scan.latest_models(scanned)
        self.assertEqual(sorted(latest), ['claude-fable-5-2', 'claude-haiku-5-5',
                                          'claude-opus-5-6', 'claude-sonnet-5-6'])
        self.assertEqual(len(latest), len(set(latest)))

    def test_muse_tiers_and_astra_minimum(self):
        self.onboarding()
        self.mock(cli, 'scan_cli_models', return_value={
            'pi': ['meta/muse-wonder', 'meta/muse-wonder-full', 'meta/muse-spark',
                   'old/gpt-6.2-astra', 'new/gpt-6.3-astra']})
        for step in ('4-2', '4-3', '4-4', '4-5'):
            with self.subTest(step=step):
                heavy = step in ('4-3', '4-5')
                text = self.invoke('wizard', step)
                self.assertIn('meta/muse-wonder`', text)
                self.assertEqual('meta/muse-wonder-full`' in text, heavy)
                self.assertEqual('meta/muse-spark`' in text, not heavy)
                self.assertEqual('old/gpt-6.2-astra`' in text, heavy)
                self.assertIn('new/gpt-6.3-astra`', text)

    def test_deepseek_maker_and_flash_review_filter(self):
        self.onboarding()
        for model in ('deepseek-v4.1-flash', 'deepseek-v4-pro', 'vendor/deepseek-v4-pro'):
            self.assertEqual(cli.model_scan.maker(model), 'deepseek')
        self.mock(cli, 'scan_cli_models', return_value={
            'dsh': ['deepseek-v4.1-flash', 'deepseek-v4-pro']})
        self.assertIn('deepseek-v4.1-flash', self.invoke('wizard', '4-2'))
        for step in ('4-4', '4-5'):
            self.assertNotIn('deepseek-v4.1-flash', self.invoke('wizard', step))
            full = self.invoke('wizard', step, '--tool', 'dsh')
            self.assertIn('deepseek-v4-pro', full)
            self.assertNotIn('deepseek-v4.1-flash', full)

    def test_model_wizard_omits_recommended_badges(self):
        self.mock(cli, 'scan_cli_models', return_value={
            'claude': ['fable', 'opus'], 'agy': ['gemini-4-neon', 'gemini-4-carbon'],
            'pi': ['openai/gpt-6.3-astra', 'other/muse-wonder']})
        text = self.invoke('wizard', '4-5', '--lang', 'ko', '--worker', 'pi:vendor/claude-sonnet-5')
        self.assertNotIn('(추천)', text)
        self.assertIn('`claude: opus`\n', text)
        self.assertIn('`agy: gemini-4-neon`\n', text)
        self.assertIn('`agy: gemini-4-carbon`\n', text)
        self.assertIn('`pi: openai/gpt-6.3-astra`\n', text)
        text = self.invoke('wizard', '4-3', '--lang', 'en', '--model', 'claude:fable')
        self.assertIn('`claude: fable`\n', text)
        self.assertNotIn('(recommended)', text)

    def test_pi_duplicates_remain_selectable_and_newer_versions_stay_visible(self):
        self.mock(cli, 'scan_cli_models', return_value={
            'pi': ['vendor/claude-opus-5-5', 'vendor/gpt-6.4-astra'],
            'claude': ['opus'], 'codex': ['gpt-6.3-astra']})
        text = self.invoke('wizard', '4-3')
        self.assertNotIn('vendor/claude-opus', text)
        self.assertIn('`claude: opus`', text)
        self.assertIn('vendor/gpt-6.4-astra', text)
        self.assertIn('vendor/claude-opus-5-5', self.invoke('wizard', '4-3', '--tool', 'pi/vendor'))

    def test_catalog_shared_by_six_steps_and_subviews(self):
        self.onboarding()
        scan = self.mock(cli, 'scan_cli_models', return_value={'claude': ['opus'], 'extra': 'timeout'})
        path = self.root / 'nested' / 'models.json'
        for n in range(1, 7):
            self.invoke('wizard', f'4-{n}', '--catalog', path)
        tools = self.invoke('wizard', '4-3', '--catalog', path, '--all-tools')
        self.assertIn('1. `claude`', tools)
        self.assertIn('- extra:', tools)
        view = self.invoke('wizard', '4-3', '--catalog', path, '--tool', 'claude')
        self.assertNotIn('unavailable', view)
        scan.assert_called_once_with()

    def test_catalog_interruption_leaves_no_partial_file(self):
        path = self.root / 'nested' / 'models.json'
        self.mock(cli, 'scan_cli_models', return_value={'claude': ['opus']})
        with patch.object(os, 'replace', side_effect=OSError('interrupted')):
            with self.assertRaises(OSError):
                cli._wizard_catalog(path)
        self.assertFalse(path.exists())
        self.assertEqual(list(path.parent.iterdir()), [])
        self.assertEqual(cli._wizard_catalog(path), {'claude': ['opus']})

    def test_scan_retries_transient_failure_once_only(self):
        self.mock(cli, 'login_status', return_value='unknown')
        self.mock(cli, 'detect_cli', side_effect={'claude': 'claude'}.get)
        for replies, expected in ((['scan failed', ['opus']], 2), (['scan failed', 'scan failed'], 2),
                                  (['timed out'], 1), (['timeout'], 1),
                                  (['Authentication required'], 1), (['no listing method'], 1)):
            with patch.object(cli.model_scan, 'scan', side_effect=replies) as scan:
                self.assertEqual(cli.scan_cli_models(), {'claude': replies[-1]})
                self.assertEqual(scan.call_count, expected)

    def test_scan_only_detects_requested_tools(self):
        self.mock(cli, 'login_status', return_value='unknown')
        detect = self.mock(cli, 'detect_cli', side_effect=lambda name: name)
        self.mock(cli.model_scan, 'scan', return_value=['opus'])
        self.assertEqual(cli.scan_cli_models(only=iter(['claude'])), {'claude': ['opus']})
        detect.assert_called_once_with('claude')

    def test_old_role_pools_split_before_independent_edits(self):
        config = self.onboarding()
        old = {'standard': [{'provider': 'claude', 'model': 'sonnet'}],
               'review': [{'provider': 'codex', 'model': 'gpt-6.3-astra'}]}
        cli.atomic_write_json(config, {'roles': old, 'profiles': {}, 'permissions': 'ask'})
        roles = cli.profiles.load_roles()
        self.assertEqual(roles['heavy_worker'], old['standard'])
        self.assertEqual(roles['heavy_review'], old['review'])
        self.invoke('set', '--role', 'standard=codex:gpt-6.1-terra', '--role', 'heavy_review=claude:opus')
        saved = cli.profiles.load_roles()
        self.assertEqual(saved['heavy_worker'], old['standard'])
        self.assertEqual(saved['review'], old['review'])
        self.assertEqual(saved['standard'][0]['model'], 'gpt-6.1-terra')
        self.assertEqual(saved['heavy_review'][0]['model'], 'opus')

    def test_change_worker_and_reviewer_offer_both_tiers(self):
        for step, ko, en in (('change-worker', '워커', 'worker'), ('change-reviewer', '리뷰어', 'reviewer')):
            self.assertIn(f'1. 라이트 {ko}\n2. 헤비 {ko}\n3. 둘 다', self.invoke('wizard', step, '--lang', 'ko'))
            self.assertIn(f'1. Light {en}\n2. Heavy {en}\n3. Both', self.invoke('wizard', step, '--lang', 'en'))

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

    def test_late_cli_hints_and_choices(self):
        config = self.onboarding()
        self.mock(subprocess, 'Popen', side_effect=AssertionError)
        self.mock(cli, 'detect_cli', side_effect=lambda name: name in ('codex', 'pi', 'agy'))
        self.mock(cli.hooks, 'status', return_value='missing')
        config.parent.mkdir()
        doc = {'profiles': {'review': {'provider': 'codex'},
                            'old': {'provider': 'pi', 'executable': 'missing'}},
               'default': 'review', 'permissions': 'bypass',
               'settings': {'parallel': 'prefer', 'other': True}}
        config.write_text(json.dumps(doc))
        before = config.read_bytes()
        output = self.invoke('profiles')
        self.assertEqual(output.count('HINT:'), 2)
        self.assertIn('HINT: Pi wake missing', output)
        guard_hint = 'HINT: Guard hooks: ask with orche setup 4-8'
        self.assertNotIn('NOTICE:', output)
        self.assertEqual(output.splitlines()[-1], guard_hint)
        with TextIOWrapper(BytesIO(), encoding='cp1252') as stream, redirect_stdout(stream):
            self.assertEqual(cli.main(['profiles']), 0)
            stream.flush()
            self.assertEqual(stream.buffer.getvalue().decode('utf-8').splitlines(), output.splitlines())
        self.assertNotIn('--add-cli codex', output)
        self.assertNotIn('--add-cli pi', output)
        self.assertNotIn('--add-cli agy', output)
        for flag in ('--add-cli', '--skip-cli'):
            self.assertIn('Would', self.invoke('init', flag, 'pi', '-n'))
            self.invoke('init', flag, 'unknown', code=2)
            self.assertIn('unknown', self.error)
        self.invoke('init', '--add-cli', 'gemini', code=2)
        self.assertIn('not detected', self.error)
        self.assertEqual(config.read_bytes(), before)
        self.invoke('init', '--add-cli', 'pi')
        doc['profiles']['pi'] = {'provider': 'pi'}
        self.assertEqual(json.loads(config.read_text()), doc)
        self.assertNotIn('--add-cli pi', self.invoke('profiles'))
        self.invoke('init', '--skip-cli', 'agy')
        doc['settings']['skip_clis'] = ['agy']
        self.assertEqual(json.loads(config.read_text()), doc)
        output = self.invoke('profiles')
        self.assertEqual(output.count('HINT:'), 2)
        self.assertEqual(output.splitlines()[-1], guard_hint)
        self.assertTrue(output.startswith(cli.profiles.format_profiles_table(doc['profiles'])
                                          + '\nPermissions: bypass\nFinish: ask\nFix cycles: 2\nDebate rounds: 2'
                                          + '\nParallel: prefer\nBriefing: show\nHINT: Pi wake missing'))

    def test_add_cli_flat_collision_and_missing_config(self):
        config = self.onboarding()
        self.mock(cli, 'detect_cli', side_effect=lambda name: name == 'pi')
        self.invoke('init', '--add-cli', 'pi', '-n')
        self.assertFalse(config.exists())
        self.invoke('init', '--add-cli', 'pi')
        self.assertEqual(json.loads(config.read_text()), {'profiles': {'pi': {'provider': 'pi'}}})
        doc = {'pi': {'provider': 'codex'}, 'default': 'pi'}
        config.write_text(json.dumps(doc))
        self.invoke('init', '--add-cli', 'pi', code=2)
        self.assertIn('already in use', self.error)
        self.assertEqual(json.loads(config.read_text()), doc)

    def test_profiles_one_line_notice_when_setup_incomplete(self):
        self.onboarding()
        self.mock(cli, 'detect_cli', side_effect=lambda name: name == 'pi')
        output = self.invoke('profiles')
        self.assertIn('Parallel: auto', output)
        self.assertIn('Setup missing. Run `orche setup`.', output)
        self.assertNotIn('Permissions unset', output)
        config = cli.profiles.default_home() / cli.profiles.GLOBAL_FILENAME
        config.parent.mkdir(parents=True, exist_ok=True)
        config.write_text(json.dumps({'profiles': {'pi': {'provider': 'pi'}}}))
        output = self.invoke('profiles')
        self.assertIn('Parallel: auto', output)
        self.assertIn('Permissions unset. Run `orche setup` to choose them.', output)
        self.assertNotIn('Setup missing', output)
        self.assertNotIn('HINT:', output)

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

    def test_init_parallel_and_profiles(self):
        config = self.onboarding()
        self.invoke('init', '--parallel', 'invalid', code=2)
        self.assertIn('--parallel', self.error)
        preview = self.invoke('init', '--parallel', 'prefer', '--dry-run')
        self.assertIn('Would set {"parallel": "prefer"}', preview)
        self.assertFalse(config.exists())
        self.invoke('init', '--fix-cycles', '3', '--permissions', 'bypass')
        self.assertEqual(self.invoke('profiles').splitlines()[-2], 'Parallel: auto')
        for choice in ('auto', 'prefer', 'ask', 'off'):
            with self.subTest(choice=choice):
                self.invoke('init', '--parallel', choice)
                self.assertEqual(json.loads(config.read_text())['settings'],
                                 {'fix_cycles': 3, 'parallel': choice})
                self.assertEqual(self.invoke('profiles').splitlines()[-2], 'Parallel: ' + choice)
        self.invoke('init', '--debate-rounds', '1')
        self.assertEqual(json.loads(config.read_text())['settings']['parallel'], 'off')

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

    def test_guide_code_mode_previews_only_and_keeps_uncertainty(self):
        guide = (SCRIPTS.parents[2] / 'docs' / 'guide.md').read_text(encoding='utf-8')
        example = guide.split('### Code mode', 1)[1].split('```python', 1)[1].split('```', 1)[0]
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
            self.assertIn('3 bypass - recommended; avoids sandbox blocks', out.getvalue())
            self.assertIn('destructive commands run without confirmation', out.getvalue())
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
        self.mock(cli, 'login_status', return_value='unknown')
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

    def test_profiles_flat_and_partial_roles_with_nested_model_id(self):
        config = self.onboarding()
        model = 'anthropic/claude-haiku-5-5'
        candidate = {'provider': 'pi', 'model': model}
        doc = {'profiles': {'reader': candidate}, 'permissions': 'ask'}
        expected = ('NAME    PROVIDER  MODEL                       DEFAULT  DESCRIPTION\n'
                    'reader  pi        anthropic/claude-haiku-5-5\n'
                    'Permissions: ask\nFinish: ask\nFix cycles: 2\nDebate rounds: 2\nParallel: auto\nBriefing: show\n')
        cli.atomic_write_json(config, doc)
        self.assertEqual(self.invoke('profiles'), expected)
        doc['roles'] = {'light': [candidate]}
        cli.atomic_write_json(config, doc)
        self.assertEqual(self.invoke('profiles'), expected + 'Candidates light: pi/' + model + '\n')
        resolved = cli.profiles.resolve_profile('pi/' + model)
        self.assertEqual((resolved['provider'], resolved['model']), ('pi', model))

    def test_profiles_and_usage(self):
        self.onboarding()
        load = self.mock(cli.profiles, 'load_profiles', return_value=[])
        table = self.mock(cli.profiles, 'format_profiles_table', return_value='table')
        self.assertEqual(self.invoke('profiles'),
                         'table\nFinish: ask\nFix cycles: 2\nDebate rounds: 2\nParallel: auto\nBriefing: show\n'
                         'Setup missing. Run `orche setup`.\n')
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
                    expected = 'first\nsecond\n\n' + cli.engine.NO_NESTED_AGENTS + '\n'
                    self.assertEqual(data['prompt'], expected)
                    self.assertNotIn(expected, data['cmd'])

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

    def test_watch_verification_overrides_old_completion_only_for_live_attempt(self):
        import datetime
        from liteorche import watch

        now = datetime.datetime.now(datetime.timezone.utc)
        worker = self.root / 'runs/run/workers/worker'
        worker.mkdir(parents=True)
        old = now - datetime.timedelta(seconds=watch.KEEP_SECONDS + 1)
        state = dict(status='COMPLETED', attempt_id='a1', updated_at=old.isoformat())
        (worker / 'state.json').write_text(json.dumps(state))
        marker = dict(pid=os.getpid(), process_start_time=watch.process_start_time(os.getpid()),
                      attempt_id='a1', started_at=old.isoformat(),
                      expires_at=(now + datetime.timedelta(seconds=1)).isoformat())
        path = worker / 'verifying.json'
        path.write_text(json.dumps(marker))
        with patch.object(watch, '_tail_events', side_effect=AssertionError('old tool call')):
            row, = watch.collect(self.root, now, now)
        self.assertEqual((row['label'], row['phase']), ('running', 'verify'))
        for lang, phase, action in [('ko', '(검증)', '검증 명령 실행 중'),
                                    ('en', '(verify)', 'Running verification')]:
            for columns in (40, 69, 70, 120):
                lines = watch.render([row], columns, lang=lang, refresh=True)
                for token in ('●', phase, action):
                    self.assertIn(token, '\n'.join(lines))
                self.assertTrue(all(watch._width(line) < columns for line in lines))
        self.assertFalse(watch.collect(self.root, now, now + datetime.timedelta(seconds=1)))
        with patch.object(watch, '_pid_alive', return_value=False):
            self.assertFalse(watch.collect(self.root, now, now))
        for change in (dict(attempt_id='other'), dict(process_start_time='other'),
                       dict(process_start_time=None)):
            path.write_text(json.dumps(dict(marker, **change)))
            self.assertFalse(watch.collect(self.root, now, now))

    def test_watch_short_model(self):
        from liteorche import watch
        for raw, expected in [('anthropic/claude-sonnet-5-6', '5.6 sonnet'),
                              ('claude-opus-5-6-20251001', '5.6 opus'), ('claude-haiku-5-5', '5.5 haiku'),
                              ('openai-codex/gpt-6.3-astra', '6.3 astra'), ('gpt-5', '5'),
                              ('gemini-4-neon-high', '4 neon'), ('gemini-helium-medium', 'helium'),
                              ('sonnet', 'sonnet'), ('', '-'), (None, '-')]:
            self.assertEqual(watch._short_model(raw), expected, raw)

    def test_watch_task_metadata_and_legacy_launch(self):
        import datetime
        from liteorche import watch

        now = datetime.datetime.now(datetime.timezone.utc)
        worker = self.root / 'runs/run/workers/internal-worker'
        worker.mkdir(parents=True)
        state = dict(status='COMPLETED', attempt_id='a1', updated_at=now.isoformat(), model='sonnet')
        (worker / 'state.json').write_text(json.dumps(state))
        launch = worker / 'launch-a1.json'
        spec = dict(title='Old title', cwd=str(self.root))
        launch.write_text(json.dumps(dict(spec=spec)))
        with patch.dict(os.environ, GIT_DIR='other', GIT_WORK_TREE='other'), \
                patch.object(watch, 'resolve_safe_executable', return_value='safe-git') as resolve, \
                patch.object(watch.subprocess, 'run', return_value=Mock(returncode=0, stdout='topic\n')) as git:
            old, = watch.collect(self.root, now, now)
            self.assertEqual((old['title'], old['phase'], old['target']), ('Old title', '-', ''))
            spec.update(step_title='Task\x1b title', phase='fix', allow=['one.py', 'two.py'])
            self.assertEqual(old['model'], 'sonnet')
            launch.write_text(json.dumps(dict(spec=spec, model='gpt-6.1-terra')))
            lines = watch.render(watch.collect(self.root, now, now), 120)
            self.assertEqual(lines[1], 'WAITING 0 · RUNNING 0 · FAILED 0 · DONE 1')
            for text in ('✓', 'DONE', '6.1 terra', '(fix)', 'Task title'):
                self.assertIn(text, lines[3])
            self.assertIn('└ Finished · gone in 5m', lines[4])
            self.assertNotIn('topic', lines[4])  # one branch: not worth a column
            self.assertNotIn('internal-worker', '\n'.join(lines))
            rows = watch.collect(self.root, now, now, show_all=True)
            self.assertIn('internal-worker', '\n'.join(watch.render(rows, 120)))
            resolve.assert_called_once_with('git', cwd=str(self.root))
            git.assert_called_once()
            self.assertEqual(git.call_args.args[0][0], 'safe-git')
            self.assertEqual(git.call_args.kwargs['encoding'], 'utf-8')
            self.assertEqual(git.call_args.kwargs['errors'], 'replace')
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

        # ask/debate archive on success: still shown until KEEP_SECONDS pass.
        for wid, age in (('w_arch_done', 60), ('w_arch_done_old', watch_mod.KEEP_SECONDS + 10)):
            make_worker('r2', wid, {
                'status': cli.rt.COMPLETED, 'attempt_id': 'a5', 'started_at': begin,
                'ended_at': (now - datetime.timedelta(seconds=age)).isoformat(),
            }, archived=True)

        with patch.object(watch_mod, '_supervisor_dead',
                          side_effect=lambda s: s.get('supervisor_pid') == 999999):
            default_rows = watch_mod.collect(self.root, started, now)
            all_rows = watch_mod.collect(self.root, started, now, show_all=True)

        self.assertEqual([r['dir'].name for r in default_rows], ['w_retry_recent', 'w_arch_done'])
        self.assertEqual(default_rows[0]['elapsed'], '01:00')
        self.assertNotIn('request_id', default_rows[0])  # IDs are for nested child runs only
        all_by_name = {r['dir'].name: r for r in all_rows}
        self.assertEqual(set(all_by_name), {'w_retry_exp', 'w_retry_recent', 'w_stale_old', 'w_arch',
                                            'w_arch_done', 'w_arch_done_old'})
        self.assertEqual(all_by_name['w_retry_exp']['elapsed'], '01:00')

        with patch.object(cli, 'watch', return_value=0) as watch_fn:
            self.invoke('watch', '-1', '-a')
            watch_fn.assert_called_once_with(True, show_all=True, lang=cli._wizard_language())

    def test_watch_short_screen_keeps_the_approval(self):
        from liteorche import watch

        row = self._watch_row(label='waiting', target='', action='needs permission: run command',
                              worker_id='w' + 'a' * 24, attempt_id='b' * 32,
                              request_id='toolu_' + 'r' * 30)
        for rows in ([row], [row, self._watch_row()]):
            for lang in ('ko', 'en'):
                lines = watch.render(rows, 40, 11, lang, refresh=True)
                self.assertLessEqual(len(lines), 11)
                text = ''.join(line.strip() for line in lines)
                for name in ('worker_id', 'attempt_id', 'request_id'):
                    self.assertIn(row[name], text)
                self.assertIn(watch._situation(row, watch._WORDS[lang])[0], text)

    def test_watch_long_request_id_fits_a_small_screen(self):
        from liteorche import watch

        row = self._watch_row(label='waiting', target='', action='needs permission: run command',
                              worker_id='w' + 'a' * 23, attempt_id='b' * 24, request_id='r' * 240)
        for lang in ('ko', 'en'):
            prompt = watch._situation(row, watch._WORDS[lang])[0]
            lines = watch.render([row, self._watch_row()], 40, 11, lang, refresh=True)
            self.assertLessEqual(len(lines), 11)
            text = ''.join(line.strip() for line in lines)
            self.assertIn(row['request_id'], text)
            self.assertIn(prompt, text)
            # Too small for the ID: keep the prompt and say where to read it.
            lines = watch.render([row], 40, 6, lang, refresh=True)
            self.assertLessEqual(len(lines), 6)
            text = '\n'.join(lines)
            self.assertIn(prompt, text)
            self.assertIn('orche watch --once', text)
            self.assertNotIn('rrr', text)

    def _watch_row(self, **changes):
        row = dict(label='running', elapsed='04:32', model='5.6 sonnet', phase='impl',
                   title='사용량 막대를 아주 길게 추가하는 작업 ' * 3, branch='main', target='cli.py',
                   more=1, action='edit: cli.py', minutes_left=None)
        row.update(changes)
        return row

    def test_watch_layout_widths_and_languages(self):
        from liteorche import watch

        rows = [self._watch_row(label='waiting', elapsed='02:10', model='6.3 astra',
                                title='로그인 처리 수정', target='', more=0,
                                action='needs permission: run command', request_id='toolu_' + 'r' * 60,
                                worker_id='w' + 'a' * 24, attempt_id='b' * 24),
                self._watch_row(title='사용량 막대 추가'),
                self._watch_row(label='failed', phase='worker 1/3', minutes_left=28, branch='topic',
                                model='a-very-long-model-name-indeed', worker='w' + 'c' * 24)]
        for lang in ('ko', 'en'):
            for columns in (40, 69, 70, 120):
                with self.subTest(lang=lang, columns=columns):
                    lines = watch.render(rows, columns, None, lang, refresh=True)
                    for line in lines:
                        self.assertLess(watch._width(line), columns, line)
                    text = ''.join(line.strip() for line in lines)
                    self.assertIn(rows[0]['request_id'], text)  # wrapped, never cut
                    self.assertEqual(columns < 70, any(l.startswith('├ ') for l in lines))
        counted = ' · '.join(watch.render(rows, 40, None, 'en')[1:3])
        self.assertEqual(counted, 'WAITING 1 · RUNNING 1 · FAILED 1 · DONE 0')
        wide = watch.render(rows[:2], 100, None, 'ko', refresh=True)
        self.assertTrue(wide[0].startswith('Orche-lite 작업 현황  '))
        self.assertTrue(wide[0].endswith(' · 2초마다 새로고침'))
        self.assertEqual(wide[1], '대기 1 · 진행 1 · 실패 0 · 완료 0')
        self.assertIn('!  02:10  대기  6.3 astra    (구현)  로그인 처리 수정', wide)
        self.assertIn(' ' * 29 + '└ 명령 실행 허락을 기다리는 중', wide)
        self.assertIn(' ' * 29 + '└ 파일 수정 중 · cli.py 외 1개', wide)
        self.assertEqual(wide[-1], '보기 전용 · Ctrl+C로 종료')
        narrow = watch.render(rows[1:2], 40, None, 'ko')
        start = narrow.index('●  04:32  진행  5.6 sonnet  (구현)')
        self.assertEqual(narrow[start + 1:start + 3], ['├ 사용량 막대 추가', '└ 파일 수정 중 · cli.py 외 1개'])
        short = watch.render(rows[1:2] * 3, 100, 12, 'en')
        self.assertNotIn('', short)
        self.assertLessEqual(len(short), 12)
        self.assertIn('… 1 more', watch.render(rows[1:2] * 3, 100, 8, 'en'))
        ascii_out = Mock(encoding='ascii')
        self.assertEqual('●└…'.translate(watch._symbols(ascii_out)), '*`~')

    def test_watch_never_exceeds_the_height(self):
        from liteorche import watch

        approval = self._watch_row(label='waiting', target='', action='needs permission: run command',
                                   worker_id='w' + 'a' * 24, attempt_id='b' * 32, request_id='r' * 60)
        for rows in ([], [self._watch_row()] * 3, [approval, self._watch_row()]):
            for lang in ('ko', 'en'):
                for columns in (40, 100):
                    for height in range(13):
                        lines = watch.render(rows, columns, height, lang, refresh=True)
                        self.assertLessEqual(len(lines), height, (len(rows), lang, columns))
        self.assertGreater(len(watch.render([approval], 40, None)), 4)  # --once is unlimited

    def test_watch_colors(self):
        from liteorche import watch

        rows = [self._watch_row(label=label, title='t') for label in
                ('waiting', 'running', 'failed', 'done')]
        text = '\n'.join(watch.render(rows, 100, None, 'en', color=True))
        for code, word in ((33, 'WAITING'), (34, 'RUNNING'), (31, 'FAILED'), (32, 'DONE')):
            self.assertIn('\x1b[%dm%s\x1b[0m' % (code, word), text)
        situations = [line for line in text.splitlines() if '└' in line]
        self.assertEqual(len(situations), 4)
        for line in situations:
            self.assertTrue(line.startswith('\x1b[2m') and line.endswith('\x1b[0m'), line)
        self.assertNotIn('\x1b', '\n'.join(watch.render(rows, 100)))
        tty = Mock(isatty=Mock(return_value=True))
        with patch.dict(os.environ, NO_COLOR='1'):
            self.assertFalse(watch._use_color(tty))

    def test_usage_screen_order_and_wrapped_totals(self):
        probes = [dict(name='x', provider='claude', status='ok', label=label, remaining_percent=80)
                  for label in ('weekly', '5h')]
        summary = {'total': {'runs': 3, 'input_tokens': 1500000, 'output_tokens': 2000,
                             'cached_tokens': 5000000, 'cache_creation_tokens': 7000,
                             'cost_usd': 12.5}}
        lines = cli.usage_screen(summary, probes, 40, 'en')
        self.assertTrue(lines[1].endswith('5h') and lines[2].endswith('weekly'), lines)
        history = lines[lines.index('') + 1:]
        self.assertGreater(len(history), 1)
        for line in history:
            self.assertLess(cli._width(line), 40, line)
        self.assertEqual(' · '.join(line.strip() for line in history),
                         'History: runs 3 · in 1.5M · out 2.0k · cached 5.0M · cache write 7.0k · $12.50')
        narrow = cli.usage_screen(summary, probes, 24, 'ko', since_hours=24)
        history = narrow[narrow.index('') + 1:]
        self.assertEqual(history[:2], ['최근 24시간 기록:', '  실행 3 · 입력 1.5M'])
        for line in history:
            self.assertLess(cli._width(line), 24, line)

    def test_watch_terminal_narrower_than_21_columns(self):
        from liteorche import watch

        approval = self._watch_row(label='waiting', target='', action='needs permission: run command',
                                   worker_id='w' + 'a' * 24, attempt_id='b' * 32, request_id='r' * 60)
        for columns in (1, 4, 8, 13, 20):
            for height in (None, 0, 3, 6, 12):
                lines = watch.render([approval, self._watch_row()], columns, height, 'ko', refresh=True)
                for line in lines:
                    self.assertLessEqual(watch._width(line), columns, line)
        text = ''.join(line.strip() for line in watch.render([approval], 8, None, 'en'))
        self.assertIn(approval['request_id'], text)  # wrapped, never cut

    def test_usage_single_account_exact_output(self):
        probes = [dict(name=provider + '-local', provider=provider, account=provider + '-only', account_email='a***@example.org',
                       status='ok', label=label, remaining_percent=100)
                  for provider, label in [('claude', '5h'), ('codex', '5h'),
                                          ('agy', 'gemini-5h'), ('agy', '3p-5h')]]
        bar = '└ ' + '█' * 20 + '  100% 남음  5시간'
        self.assertEqual(cli.usage_screen({}, probes, 100, 'ko'), [
            'Claude', bar, '', 'Codex', bar, '', 'Antigravity · Gemini', bar, '',
            'Antigravity · Claude·GPT', bar, '', '누적 기록: 없음'])
        self.assertEqual(cli.format_usage({}, probes),
                         'claude-local claude 5h 100% left\n'
                         'codex-local codex 5h 100% left\n'
                         'agy-local agy gemini-5h 100% left\n'
                         'agy-local agy 3p-5h 100% left\nledger: empty')

    def test_usage_account_groups_and_width(self):
        base = dict(name='q', provider='claude', label='5h', status='ok', remaining_percent=75)
        probes = [base, dict(base, account='work', remaining_percent=25), dict(base, label='weekly')]
        self.assertEqual(cli.format_usage({}, probes),
                         'q claude 5h 75% left account=default\n'
                         'q claude 5h 25% left account=work\n'
                         'q claude weekly 75% left account=default\nledger: empty')
        for lang, default in [('ko', '계정 '), ('en', 'Account ')]:
            for columns in (24, 40, 100):
                for color in (False, True):
                    with self.subTest(lang=lang, columns=columns, color=color):
                        lines = cli.usage_screen({}, probes, columns, lang, color=color)
                        self.assertEqual(lines[0], 'Claude · ' + default + '1')
                        self.assertIn('75%', lines[1])
                        self.assertIn('75%', lines[2])
                        self.assertEqual(lines[4], 'Claude · ' + default + '2')
                        self.assertIn('25%', lines[5])
                        if columns == 40 and color:
                            self.assertIn('\x1b[', lines[1])
                        for line in lines:
                            visible = re.sub(r'\x1b\[[0-9;]*m', '', line)
                            self.assertLess(cli._width(visible), columns, line)

    def test_usage_custom_account_label(self):
        row = dict(name='q', provider='codex', account='work', account_label='팀',
                   status='ok', remaining_percent=42)
        for probes in ([row], [row, dict(row, account='other', account_label='팀')]):
            lines = cli.usage_screen({}, probes, 40, 'en')
            expected = ['Codex · 팀'] if len(probes) == 1 else ['Codex · 팀 (1)', 'Codex · 팀 (2)']
            self.assertEqual([line for line in lines if line.startswith('Codex')], expected)
            self.assertEqual(cli.format_usage({}, probes),
                             'q codex 42% left account=팀\n' * len(probes) + 'ledger: empty')

    def test_screen_account_names_are_private_to_the_terminal(self):
        row = dict(provider='claude', name='q', status='ok', remaining_percent=42)
        email = 'al***e@example.org'
        probes = [dict(row, account_email=email, account_label='Team'),
                  dict(row, account='internal-a', account_email=email),
                  dict(row, account='internal-b', account_email=email),
                  dict(row, account='internal-c')]
        lines = cli.usage_screen({}, probes, 100, 'en')
        self.assertEqual([s for s in lines if s.startswith('Claude')], [
            'Claude · Team', 'Claude · ' + email + ' (1)', 'Claude · ' + email + ' (2)',
            'Claude · Account 4'])
        self.assertNotIn('internal-', '\n'.join(lines))
        pipe = cli.format_usage({}, probes)
        self.assertNotIn(email, pipe)
        self.assertIn('account=internal-a', pipe)
        self.assertIn('account=Team', pipe)

    def test_usage_codex_resets_only_local_account(self):
        sessions = self.root / 'sessions'
        sessions.mkdir()
        limits = {'primary': {'used_percent': 90, 'resets_at': 1}}
        (sessions / 'log.jsonl').write_text(json.dumps({'rate_limits': limits}), encoding='utf-8')
        accounts = [cli.usage._Account('codex', folders=[self.root], key=key)
                    for key in (None, 'local')]
        live = dict(name='codex-local', provider='codex', status='ok', label='5h',
                    remaining_percent=37, _oauth=True)
        local = dict(live, account='local', _oauth=False, remaining_percent=10)
        with patch.object(cli.usage, '_discover_accounts', return_value=(accounts, {}, {})):
            rows = cli._with_codex_resets([live, local])
        self.assertEqual(len(rows), 2)
        self.assertEqual(rows[0], live)
        self.assertEqual(rows[1]['account'], 'local')
        self.assertEqual(rows[1]['remaining_percent'], 100)
        self.assertEqual(local['remaining_percent'], 10)

    def test_usage_display_setting_and_overrides(self):
        probes = [dict(provider='codebuddy', status='ok', remaining_percent=80,
                       credits_remaining=800, credits_total=1000),
                  dict(provider='deepseek', status='ok', remaining_percent=None, balance=12.4, currency='USD')]
        self.mock(cli.usage, 'load_and_run_usage_probes', return_value=probes)
        remaining = 'codebuddy 80% left credits=800/1000\ndeepseek balance=$12.40\nledger: runs=0\n'
        used = remaining.replace('80% left credits=800', '20% used credits=200')
        self.assertEqual(self.invoke('usage'), remaining)
        self.assertEqual(self.invoke('usage', '--used'), used)
        self.invoke('set', '--usage-display', 'used')
        self.assertEqual(self.invoke('usage'), used)
        self.assertEqual(self.invoke('usage', '--remaining'), remaining)
        self.assertEqual(self.invoke('usage'), used)
        self.invoke('set', '--usage-display', 'remaining')
        self.assertEqual(self.invoke('usage'), remaining)
        self.invoke('usage', '--remaining', '--used', code=2)
        with self.assertRaises(cli.profiles.ProfileError):
            cli.profiles.validate_setting('usage_display', 'invalid')

    def test_usage_credits_and_balance_screen(self):
        pool = dict(provider='codebuddy', status='ok', remaining_percent=80, credits_remaining=800,
                    credits_total=1000, credits_unit='credits')
        balance = dict(provider='deepseek', status='ok', remaining_percent=None, balance=12.4, currency='USD')
        for lang, remaining, used, unit, label in [('ko', '남음', '사용', '크레딧', '잔액'),
                                                   ('en', 'left', 'used', 'credits', 'Balance')]:
            for columns in (24, 40, 100):
                for mode, percent, word, amount in [('remaining', 80, remaining, 800), ('used', 20, used, 200)]:
                    lines = cli.usage_screen({}, [pool, balance], columns, lang, usage_display=mode)
                    self.assertIn('CodeBuddy', lines)
                    self.assertIn(f'{percent}% {word}', lines[1])
                    self.assertEqual(lines[1].count('█'), percent // (5 if columns == 100 else 10))
                    self.assertIn(f'{amount} / 1,000 {unit}', '\n'.join(lines))
                    self.assertEqual(lines[lines.index('DeepSeek') + 1], f'└ {label} $12.40')
                    self.assertTrue(all(cli._width(line) < columns for line in lines))
        for currency, text in [('CNY', '¥12.40'), ('KRW', '₩12.40'), ('EUR', '12.4 EUR')]:
            self.assertIn('balance=' + text, cli.format_usage({}, [dict(balance, currency=currency)]))
        credits = dict(balance, currency=None, unit='credits', balance=420)
        self.assertIn('balance=420 credits', cli.format_usage({}, [credits]))
        for left, tone in [(79, '32'), (50, '33'), (10, '31')]:
            row = dict(pool, remaining_percent=left)
            line = cli.usage_screen({}, [row], 100, 'en', color=True, usage_display='used')[1]
            self.assertIn('\x1b[' + tone + 'm', line)
            self.assertIn(f'{100 - left}% used', line)

    def test_usage_credit_bounds_and_complementary_percentages(self):
        for left, remaining, used in [(-50, 0, 100), (120, 100, 0)]:
            pool = dict(provider='codebuddy', status='ok', credits_remaining=left, credits_total=100,
                        remaining_percent=79.6)
            for mode, label, amount, filled in [('remaining', '80% left', remaining, 16),
                                                ('used', '20% used', used, 4)]:
                line = cli.usage_screen({}, [pool], 100, 'en', usage_display=mode)[1]
                self.assertIn(label, line)
                self.assertEqual(line.count('█'), filled)
                self.assertIn(f'  {amount} / 100 credits', line)
                pipe = cli.format_usage({}, [pool], usage_display=mode)
                self.assertIn(f'credits={amount}/100', pipe)

    def test_usage_screen_and_pipe(self):
        import datetime

        soon = datetime.datetime.now(datetime.timezone.utc) + datetime.timedelta(days=9)
        probes = [
            dict(name='claude-local', provider='claude', status='ok', label='5h',
                 remaining_percent=97, reset_at=soon.isoformat()),
            dict(name='claude-local', provider='claude', status='ok', label='weekly',
                 remaining_percent=9, reset_at=None),
            dict(name='agy-local', provider='agy', status='ok', label='3p-weekly',
                 remaining_percent=100, reset_at=soon.isoformat()),
            dict(name='q', provider=None, status='error', error='exit code 1: private stderr')]
        summary = {'total': {'runs': 3, 'input_tokens': 1500000, 'output_tokens': 2000,
                             'cached_tokens': 5, 'cost_usd': 1.5}}
        for lang in ('ko', 'en'):
            for columns in (40, 69, 70, 120):
                with self.subTest(lang=lang, columns=columns):
                    lines = cli.usage_screen(summary, probes, columns, lang)
                    for line in lines:
                        self.assertLess(cli._width(line), columns, line)
                    self.assertNotIn('private', '\n'.join(lines))
        wide = cli.usage_screen(summary, probes, 100, 'ko')
        day = '%d/%d %s' % (soon.astimezone().month, soon.astimezone().day,
                            soon.astimezone().strftime('%H:%M'))
        self.assertEqual(wide[:3], ['Claude', '├ ' + '█' * 19 + '░   97% 남음  5시간 · ' + day + ' 초기화',
                                    '└ ' + '█' * 2 + '░' * 18 + '    9% 남음  주간'])
        self.assertIn('Antigravity · Claude·GPT', wide)
        self.assertIn('└ ' + '█' * 20 + '  100% 남음  주간', wide)
        self.assertIn('└ 확인 못 함 · exit code 1', wide)
        narrow = cli.usage_screen(summary, probes, 40, 'en')
        self.assertEqual(narrow[1], '├ ' + '█' * (19 - len(day)) + '   97% left  5h · ' + day)
        self.assertIn('Antigravity · Claude & GPT', narrow)
        colored = '\n'.join(cli.usage_screen(summary, probes, 100, 'en', color=True))
        self.assertIn('\x1b[32m', colored)
        self.assertIn('\x1b[31m', colored)
        with patch.object(cli.usage, 'load_and_run_usage_probes', return_value=probes[-1:]), \
                patch.object(cli.usage, 'read_codex_local_quota') as codex:
            self.assertEqual(self.invoke('usage', '--lang', 'ko'),
                             'q ERROR: exit code 1\nledger: runs=0\n')
            codex.assert_not_called()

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


class ScreenLanguageTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.home = Path(folder.name)
        env = patch.dict(os.environ, {'LITEORCHE_HOME': str(self.home)})
        env.start()
        self.addCleanup(env.stop)
        for name in ('LC_ALL', 'LC_MESSAGES', 'LANG', 'LANGUAGE'):
            os.environ.pop(name, None)
        cli._macos_language.cache_clear()
        self.addCleanup(cli._macos_language.cache_clear)

    def detect(self, platform, **env):
        with patch.object(cli.sys, 'platform', platform), patch.dict(os.environ, env):
            return cli._wizard_language()

    def defaults(self, output=b'', code=0, **kwargs):
        cli._macos_language.cache_clear()
        kwargs.setdefault('return_value', subprocess.CompletedProcess([], code, output, b''))
        return patch.object(cli.subprocess, 'run', **kwargs)

    def test_macos_first_language_is_read_once(self):
        with self.defaults(b'(\n    "ko-KR",\n    "en-US"\n)\n') as run:
            self.assertEqual(self.detect('darwin', LANG='C.UTF-8'), 'ko')
            self.assertEqual(self.detect('darwin', LANG='en_US.UTF-8'), 'ko')
        run.assert_called_once()
        self.assertEqual(run.call_args[0][0], ['/usr/bin/defaults', 'read', '-g', 'AppleLanguages'])
        self.assertLessEqual(run.call_args[1]['timeout'], 2)
        self.assertFalse(run.call_args[1].get('shell'))
        with self.defaults(b'(\n    en,\n    ko\n)\n'):
            self.assertEqual(self.detect('darwin', LANG='ko_KR.UTF-8'), 'en')

    def test_macos_failures_fall_back_to_the_locale(self):
        failures = (dict(side_effect=OSError), dict(side_effect=subprocess.TimeoutExpired('defaults', 1)),
                    dict(code=1, output=b'(ko)'), dict(output=b'(\n)\n'))
        for failure in failures:
            with self.subTest(failure=failure), self.defaults(**failure) as run:
                self.assertEqual(self.detect('darwin', LANG='ko_KR.UTF-8'), 'ko')
                self.assertEqual(self.detect('darwin', LANG='C.UTF-8'), 'en')
                run.assert_called_once()

    def test_windows_uses_the_display_language(self):
        windll = Mock()
        with patch.object(ctypes, 'windll', windll, create=True):
            for langid, language in ((0x0412, 'ko'), (0x0409, 'en'), (0x0411, 'en')):
                windll.kernel32.GetUserDefaultUILanguage.return_value = langid
                self.assertEqual(self.detect('win32', LANG='ko_KR'), language)
            windll.kernel32.GetUserDefaultUILanguage.side_effect = OSError
            self.assertEqual(self.detect('win32', LANG='ko_KR'), 'ko')
            self.assertEqual(self.detect('win32'), 'en')
        windll.kernel32.GetUserDefaultLCID.assert_not_called()

    def test_linux_follows_gettext(self):
        cases = (({}, 'en'), ({'LANG': 'ko_KR.UTF-8'}, 'ko'),
                 ({'LANG': 'ko_KR', 'LC_MESSAGES': 'en_US'}, 'en'),
                 ({'LC_MESSAGES': 'ko_KR', 'LC_ALL': 'en_US'}, 'en'),
                 ({'LANG': 'en_US', 'LC_ALL': 'ko_KR'}, 'ko'),
                 ({'LANG': 'en_US', 'LANGUAGE': 'ko'}, 'ko'),
                 ({'LANG': 'en_US', 'LANGUAGE': 'fr:ko:en'}, 'ko'),
                 ({'LANG': 'ko_KR', 'LANGUAGE': 'en_US:ko'}, 'en'),
                 ({'LANG': 'ko_KR', 'LANGUAGE': 'fr'}, 'en'),
                 ({'LANG': 'C.UTF-8', 'LANGUAGE': 'ko'}, 'en'),
                 ({'LC_ALL': 'C', 'LANG': 'ko_KR', 'LANGUAGE': 'ko'}, 'en'))
        for env, language in cases:
            with self.subTest(env=env):
                self.assertEqual(self.detect('linux', **env), language)

    def test_lang_then_saved_then_system(self):
        config = self.home / cli.profiles.GLOBAL_FILENAME
        with patch.object(cli, '_system_language', return_value='en'), \
                patch.object(cli, 'watch', return_value=0) as watch:
            for stored, args, language in (('ko', [], 'ko'), ('ko', ['--lang', 'en'], 'en'),
                                           (None, [], 'en'), (None, ['--lang', 'ko'], 'ko')):
                config.write_text(json.dumps({'settings': {'language': stored} if stored else {}}),
                                  encoding='utf-8')
                self.assertEqual(cli.main(['watch', '--once', *args]), 0)
                self.assertEqual(watch.call_args[1]['lang'], language)
            for bad in ('{"settings": {"language": "fr"}}', '{"settings": {"language": ["ko"]}}',
                        '{"settings": 1}', '{broken'):
                config.write_text(bad, encoding='utf-8')
                self.assertEqual(cli._wizard_language(), 'en')
        with self.assertRaises(cli.profiles.ProfileSecurityError):
            cli.profiles.validate_local_config({'settings': {'language': 'ko'}})
