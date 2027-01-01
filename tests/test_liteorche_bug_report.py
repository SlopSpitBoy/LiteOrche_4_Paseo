"""Exercise public report boundaries without running gh or contacting GitHub."""

from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch
from urllib.parse import unquote_plus

SCRIPTS = Path(__file__).resolve().parents[1] / 'skills' / 'orche-lite' / 'scripts'
sys.path.insert(0, str(SCRIPTS))
try:
    from liteorche import api, bug_report as reports, cli, detach, orchestration as orch, profiles
    from liteorche.providers.base import Capabilities, Event
finally:
    sys.path.pop(0)

PRIVATE = 'PRIVATE_MARKER'
BLOCKED = ('GH_TOKEN', 'GITHUB_TOKEN', 'GH_ENTERPRISE_TOKEN', 'GITHUB_ENTERPRISE_TOKEN',
           'GH_HOST', 'GH_REPO')


class Stream(StringIO):
    def reconfigure(self, **kwargs):
        pass


class BugReportTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(prefix=PRIVATE)
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.records = self.root / 'crashes' / 'recent.json'
        self.login = 'test-account'
        self.posts = []
        self.outcome = reports.ISSUES + '/42\n'
        self.exe = str(self.root / 'gh')
        self.start(patch.dict(os.environ, LITEORCHE_HOME=str(self.root),
                              **dict.fromkeys(BLOCKED, PRIVATE)))
        self.start(patch.object(cli, '_wizard_language', return_value='en'))
        self.resolve = self.start(patch.object(reports, 'resolve_safe_executable', return_value=self.exe))
        self.run_gh = self.start(patch.object(subprocess, 'run', side_effect=self.fake_gh))

    def start(self, mock):
        self.addCleanup(mock.stop)
        return mock.start()

    def fake_gh(self, argv, **kwargs):
        self.assertEqual(argv[0], self.exe)
        self.assertFalse(kwargs['shell'])
        self.assertGreater(kwargs['timeout'], 0)
        self.assertFalse(set(BLOCKED).intersection(k.upper() for k in kwargs['env']))
        if argv[1:3] == ['auth', 'status']:
            self.assertIn('github.com', argv)
            self.assertIsNone(kwargs['input'])
            account = dict(host='github.com', active=True, state='success', login=self.login, token=PRIVATE)
            output = json.dumps({'hosts': {'github.com': [account]}})
        else:
            self.assertEqual(argv[1:5], ['issue', 'create', '--repo', 'github.com/SlopSpitBoy/Orche-lite'])
            self.assertEqual(argv[-2:], ['--body-file', '-'])
            self.assertEqual(self.rows()[0]['state'], 'unknown')
            self.posts.append((argv[argv.index('--title') + 1], kwargs['input']))
            output = self.outcome
            if isinstance(output, Exception):
                raise output
        return subprocess.CompletedProcess(argv, 0, stdout=output.encode())

    def rows(self):
        return json.loads(self.records.read_text(encoding='utf-8'))

    def invoke(self, *args, rc=0):
        out, err = StringIO(), StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            code = cli.main(args)
        self.assertEqual(code, rc, err.getvalue())
        return out.getvalue(), err.getvalue()

    def assert_notice(self, text, *, ko=False):
        row = self.rows()[0]
        command = 'orche bug-report ' + row['id']
        self.assertEqual(text.count('orche bug-report'), 1)
        if ko:
            expected = (f'orche 내부 오류입니다. 해당 버그를 GitHub 이슈나 이메일({reports.EMAIL})로 보고해 주시면 개발에 도움이 됩니다.\n\n'
                        '연결해둔 GitHub 계정이 있으시면 자동으로 양식에 맞춰 이슈보고를 할 수 있습니다.\n\n'
                        '개인정보나 민감한 정보는 자동으로 제외되며, 보내기 전에 전문을 먼저 보여드리고 게시 허락을 받습니다.\n\n'
                        '연결된 계정이 없으면 이메일 전송이나 GitHub 수동 게시를 위한 링크, 제목, 내용을 바로 복사할 수 있게끔 출력해드립니다.\n\n'
                        '아직 아무것도 전송하지 않았습니다. 혹시 이슈 보고를 하시겠어요?\n---\n'
                        'NEXT: (AI) 무슨 오류가 났는지 짧게 설명한 뒤, 위의 "orche 내부 오류"부터 질문까지를 줄바꿈 포함해 요약·생략·바꿔 말하기 없이 글자 그대로 복사해 보여주고 답을 기다리세요. '
                        f'동의하면 직접 실행: {command}\n')
        else:
            expected = (f'Internal orche error. Reporting this bug via GitHub issue or email ({reports.EMAIL}) helps development.\n\n'
                        'If you have a connected GitHub account, the issue can be formatted and submitted automatically.\n\n'
                        'Personal or sensitive data is excluded automatically, and you will see the full text for approval before anything is sent.\n\n'
                        'If no account is connected, we will output a prefilled GitHub link along with the title and body ready to copy for email or manual posting.\n\n'
                        'Nothing has been sent yet. Would you like to report this issue?\n---\n'
                        'NEXT: (AI) Briefly explain what failed, then copy the text from "Internal orche error" through the question verbatim—preserving line breaks and without summarizing, omitting, or paraphrasing—and wait. '
                        f'If the user agrees, run this yourself: {command}\n')
        self.assertTrue(text.endswith('\n\n' + expected), text)
        self.assertNotIn(PRIVATE, expected)
        self.assertNotIn(self.login, expected)
        return text[:-len('\n\n' + expected)]

    def test_unhandled_status_traceback_precedes_notice(self):
        script = '''
import sys
from liteorche import cli, detach, bug_report
cli._wizard_language = lambda: 'ko'
bug_report.resolve_safe_executable = lambda *a, **kw: print('unexpected gh lookup')
def fail(*args, **kwargs):
    raise AttributeError('PRIVATE_MARKER')
detach.watch = fail
sys.exit(cli.main(['status', 'PRIVATE_MARKER']))
'''
        with subprocess.Popen([sys.executable, '-c', script], cwd=SCRIPTS, encoding='utf-8',
                              stdout=subprocess.PIPE, stderr=subprocess.PIPE) as proc:
            out, err = proc.communicate(timeout=15)
        self.assertEqual(proc.returncode, 1)
        self.assertEqual(out, '')
        trace = self.assert_notice(err, ko=True)
        self.assertTrue(trace.startswith('Traceback (most recent call last):'), trace)
        self.assertIn('in <module>', trace)
        self.assertTrue(trace.endswith('AttributeError: ' + PRIVATE), trace)

    def test_handled_errors_and_sent_fingerprint(self):
        with patch.object(api, 'ask', self.wrapped_failure):
            out, err = self.invoke('ask', 'codex', PRIVATE, rc=7)
        self.assertEqual(out, '')
        self.assertEqual(self.assert_notice(err), 'ask: original')
        self.resolve.assert_not_called()
        rid = self.rows()[0]['id']
        _, digest = self.preview(rid)
        self.invoke('bug-report', '--send', rid, '--hash', digest)
        self.resolve.reset_mock()
        self.run_gh.reset_mock()
        with patch.object(api, 'ask', side_effect=KeyError(PRIVATE)):
            _, err = self.invoke('ask', 'codex', PRIVATE, rc=2)
        self.assertEqual(self.assert_notice(err), 'ask: ' + repr(PRIVATE))
        before = self.rows()
        with patch.object(api, 'ask', self.wrapped_failure):
            _, err = self.invoke('ask', 'codex', PRIVATE, rc=7)
        self.assertEqual(err, 'ask: original\nThis internal orche error was already reported.\n')
        self.assertEqual(self.rows(), before)
        self.resolve.assert_not_called()
        self.run_gh.assert_not_called()

    def test_json_system_exit_message_excludes_notice(self):
        def fail(args):
            try:
                raise TypeError(PRIVATE)
            except TypeError:
                print('run: original', file=sys.stderr)
                raise SystemExit(2)
        with patch.object(cli, 'json_run', fail):
            out, err = self.invoke('run', 'plan', str(self.root / 'state'), '-n', '--json', rc=2)
        self.assertEqual(json.loads(out), dict(schema_version=1, ok=False, command='run', exit_code=2,
                                              result=None, error=dict(code='invalid_request', message='run: original')))
        self.assertEqual(self.assert_notice(err), 'run: original')
        self.resolve.assert_not_called()

    def crash(self):
        # Spoof a real module and filename, but not a shipped function.
        namespace = {'__name__': 'liteorche.cli'}
        exec(compile(f'def {PRIVATE}(*a, **kw): raise KeyError("{PRIVATE}_message")',
                     cli.__file__, 'exec'), namespace)
        prompt = self.root / 'question.txt'
        prompt.write_text(PRIVATE + '_prompt', encoding='utf-8')
        with patch.object(api, 'ask', namespace[PRIVATE]):
            out, err = self.invoke('ask', PRIVATE + '_provider', '@' + str(prompt),
                                   '--run-id', PRIVATE + '_argument', '--json', rc=2)
        self.assertEqual(json.loads(out)['error'], {'code': 'invalid_request',
                                                   'message': repr(PRIVATE + '_message')})
        self.assertEqual(self.assert_notice(err), 'ask: ' + repr(PRIVATE + '_message'))
        return re.search('orche bug-report ([a-f0-9]{12})', err)[1]

    def preview(self, report_id):
        text, err = self.invoke('bug-report', report_id)
        self.assertFalse(err)
        self.assertNotIn(PRIVATE, unquote_plus(text))
        if '/new?' in text:
            self.assertNotIn('NEXT:', text)
            self.assertNotIn(report_id, text)
            self.assertNotRegex(text, r'[0-9a-f]{64}')
            return text, None
        return text, re.search(r'--hash ([0-9a-f]{64})$', text)[1]

    def test_exact_preview_and_single_send(self):
        rid = self.crash()
        self.run_gh.assert_not_called()
        row, = self.rows()
        self.assertNotIn(PRIVATE, self.records.read_text(encoding='utf-8'))
        self.assertEqual(row['provider'], 'generic')
        self.assertIn('cli.ask_worker', row['frames'])
        text, digest = self.preview(rid)
        title, body = reports._issue(row)
        self.assertRegex(title, r'\[bug\] KeyError in ask \([0-9a-f]{12}\)')
        command = f'orche bug-report --send {rid} --hash {digest}'
        self.assertEqual(text, f'Public repository: {reports.REPO}\nPosting account: {self.login}\n'
                         f'```text\nTitle: {title}\nBody:\n{body}\n```\n'
                         f'Send this publicly to GitHub as shown? (To send by email instead, copy the title and body above to {reports.EMAIL}.)\n---\n'
                         'NEXT: (AI) Copy only the text from "Public repository" through the question verbatim—do not summarize, omit, or paraphrase—and wait. '
                         f'Run this yourself only if the user approves sending after seeing this preview: {command}\n')
        text, _ = self.invoke('bug-report', rid, '--lang', 'ko')
        self.assertEqual(text, f'공개 저장소: {reports.REPO}\n게시 계정: {self.login}\n'
                         f'```text\n제목: {title}\n본문:\n{body}\n```\n'
                         f'이대로 GitHub에 보내도 될까요? (이메일로 직접 보내시려면 위 제목과 본문을 {reports.EMAIL}으로 복사해 보내주세요.)\n---\n'
                         'NEXT: (AI) 위의 "공개 저장소"부터 질문까지만 요약·생략·바꿔 말하기 없이 글자 그대로 복사해 보여주고 답을 기다리세요. '
                         f'이 화면을 본 사용자가 보내라고 답한 뒤에만 직접 실행: {command}\n')
        self.assertFalse(self.posts)
        send = ('bug-report', '--send', rid, '--hash')
        self.invoke(*send, 'wrong', rc=2)
        self.records.write_text(json.dumps([dict(row, provider='codex')]), encoding='utf-8')
        self.invoke(*send, digest, rc=2)
        self.records.write_text(json.dumps([row]), encoding='utf-8')
        self.login = 'another-account'
        self.invoke(*send, digest, rc=2)
        self.assertFalse(self.posts)
        self.login = 'test-account'
        self.invoke(*send, digest, '--lang', 'ko')
        self.invoke(*send, digest, rc=1)
        self.assertEqual(self.posts, [(title, body.encode('utf-8'))])
        self.assertEqual(self.rows()[0]['state'], 'sent')
        self.assertNotIn(PRIVATE, self.records.read_text(encoding='utf-8'))

    def test_absent_or_uncertain_login_uses_prefilled_url(self):
        rid = self.crash()
        self.resolve.side_effect = FileNotFoundError(PRIVATE)
        text, _ = self.preview(rid)
        self.assertIn(reports.ISSUES + '/new?', text)
        self.assertIn('Exception: KeyError', unquote_plus(text.split('/new?')[1]))
        self.resolve.side_effect = None
        for extension in ('.CMD', '.bat'):
            self.resolve.return_value = self.exe + extension
            self.assertIn('/new?', self.preview(rid)[0])
        self.run_gh.assert_not_called()
        self.resolve.return_value = self.exe
        _, digest = self.preview(rid)
        self.login = None
        out, _ = self.invoke('bug-report', '--send', rid, '--hash', digest, rc=1)
        self.assertIn('/new?', out)
        self.assertNotIn(PRIVATE, unquote_plus(out))
        self.run_gh.side_effect = subprocess.CalledProcessError(1, PRIVATE)
        self.assertIn('/new?', self.preview(rid)[0])
        self.assertFalse(self.posts)

    def test_ambiguous_send_is_never_retried(self):
        for outcome in (subprocess.TimeoutExpired(PRIVATE, 15), 'unexpected ' + PRIVATE):
            rid = self.crash()
            _, digest = self.preview(rid)
            self.outcome = outcome
            before = len(self.posts)
            for _ in range(2):
                text, _ = self.invoke('bug-report', '--send', rid, '--hash', digest, rc=1)
                self.assertIn('Do not retry', text)
                self.assertNotIn(PRIVATE, text)
                self.assertNotIn('/new?', text)
            self.assertEqual(len(self.posts), before + 1)

    def test_no_record_retention_and_untrusted_files(self):
        out, _ = self.invoke('bug-report')
        self.assertIn('Python:', out)
        self.assertIn('/new?', out)
        self.run_gh.assert_not_called()
        ids = [self.crash() for _ in range(4)]
        self.assertEqual([r['id'] for r in self.rows()], ids[:0:-1])
        out, _ = self.invoke('bug-report', '--lang', 'ko')
        self.assertIn('게시 계정:', out)
        self.assertIn(ids[-1], out)
        for frame in ('cli.' + PRIVATE, PRIVATE + '.main'):
            row = self.rows()[0]
            row['frames'] = [frame]
            self.records.write_text(json.dumps([row]), encoding='utf-8')
            out, _ = self.invoke('bug-report', ids[-1])
            self.assertNotIn(PRIVATE, unquote_plus(out))
            self.assertNotIn('Exception:', out)

    @staticmethod
    def wrapped_failure(*args, **kwargs):
        try:
            raise AttributeError(PRIVATE)
        except AttributeError as exc:
            raise api.LiteOrcheError('original', exit_code=7) from exc

    def test_system_exit_context_and_cycle(self):
        for cmd in ('run', 'run-parallel'):
            err = StringIO()
            with patch.object(api, cmd.replace('-', '_'), self.wrapped_failure), redirect_stderr(err):
                with self.assertRaises(SystemExit) as raised:
                    cli.main([cmd, 'plan', str(self.root / 'state'), '-n'])
            self.assertEqual(raised.exception.code, 7)
            self.assertEqual(self.assert_notice(err.getvalue()), cmd + ': original')
            self.assertEqual(self.rows()[0]['error'], 'AttributeError')
        loop = api.LiteOrcheError(PRIVATE)
        loop.__cause__ = loop
        self.assertIsNone(reports.record(loop, SimpleNamespace(cmd='run')))

    def step_plan(self, failures, *, parallel=False, review=False):
        self.start(patch.object(tempfile, 'gettempdir', return_value=str(self.root)))
        self.start(patch.object(orch, 'start_warnings', return_value=[]))
        self.start(patch.object(orch, '_usage_checker', return_value=lambda step: (None, [])))
        self.start(patch.object(orch, 'snapshot', return_value={}))
        self.start(patch.object(orch, 'dispatch', side_effect=failures))
        if parallel:
            self.start(patch.object(orch, 'in_git_repo', return_value=True))
            self.start(patch.object(orch, 'git_root', return_value=str(self.root)))
            self.start(patch.object(orch, 'git_head', return_value='a' * 40))
            self.start(patch.object(orch.ParallelRun, '_ensure_worktree', side_effect=lambda wt, sid, *_:
                                   dict(path=str(self.root), step_id=sid, branch=sid, base_sha='a' * 40)))
            self.start(patch.object(orch.worktrees, 'predict_conflicts', return_value={'worktrees': {}}))
        steps = [dict(step_id='s' + str(i), title=PRIVATE, provider='fake', brief=PRIVATE + '_prompt',
                      allow=[], read_only=True, review=review, review_provider='fake')
                 for i in range(len(failures))]
        plan = self.root / 'plan.json'
        plan.write_text(json.dumps(dict(cwd=str(self.root), steps=steps)), encoding='utf-8')
        return str(plan), str(self.root / 'state')

    def assert_step_report(self, text, command, error):
        row, = self.rows()
        self.assertEqual((row['command'], row['error']), (command, error))
        self.assertNotIn(PRIVATE, self.records.read_text(encoding='utf-8'))
        self.assert_notice(text)
        self.resolve.assert_not_called()

    def test_run_step_failure_and_resume(self):
        plan, state = self.step_plan([KeyError(PRIVATE + '_message')])
        out, err = self.invoke('run', plan, state, '--json', rc=1)
        data = json.loads(out)
        self.assertEqual(data['error']['code'], 'run_error')
        self.assertEqual(data['result']['steps'][0]['status'], 'FAILED')
        self.assertNotIn('bug-report', out)
        self.assert_step_report(err, 'run', 'KeyError')
        before = self.rows()
        _, err = self.invoke('run', plan, state, '--json', rc=1)
        self.assertNotIn('bug-report', err)
        self.assertEqual(self.rows(), before)

    def test_detached_step_failure(self):
        plan, state = self.step_plan([TypeError(PRIVATE + '_message')])
        job = dict(command='run', launch_id='test', log=str(self.root / 'log'),
                   args=dict(plan=plan, state=state, run_id=None, notify_agent=None))
        with redirect_stdout(Stream()) as out, redirect_stderr(Stream()) as err:
            self.assertEqual(detach.child([json.dumps(job)]), 1)
        self.assertNotIn('bug-report', out.getvalue() + err.getvalue())
        text, _ = self.invoke('status', state)
        self.assert_step_report(text, 'run', 'TypeError')

    def test_parallel_first_internal_step_failure(self):
        files = self.step_plan([ValueError('ordinary'), TypeError(PRIVATE), KeyError(PRIVATE)],
                               parallel=True)
        out, err = self.invoke('run-parallel', *files, '--json', rc=1)
        self.assertEqual([s['status'] for s in json.loads(out)['result']['steps']], ['FAILED'] * 3)
        self.assert_step_report(err, 'run-parallel', 'TypeError')

    def test_reviewed_parallel_step_failure(self):
        files = self.step_plan([AttributeError(PRIVATE)], parallel=True, review=True)
        _, err = self.invoke('run-parallel', *files, '--json', rc=1)
        self.assert_step_report(err, 'run-parallel', 'AttributeError')

    def test_ordinary_step_failure_has_no_hint(self):
        files = self.step_plan([orch.RunError('worker failed')])
        out, err = self.invoke('run', *files, '--json', rc=1)
        self.assertEqual(json.loads(out)['error'], {'code': 'run_error', 'message': 'worker failed'})
        self.assertNotIn('bug-report', err)
        self.assertFalse(self.records.exists())

    def test_detached_failure_visible_in_text_only(self):
        state = self.root / 'state'
        job = dict(command='run', launch_id='test', log=str(self.root / 'log'),
                   args=dict(plan='plan', state=str(state), run_id=None, notify_agent=None))
        with patch.object(api, 'run', self.wrapped_failure), redirect_stdout(Stream()), redirect_stderr(Stream()):
            self.assertEqual(detach.child([json.dumps(job)]), 7)
        rid = self.rows()[0]['id']
        text, _ = self.invoke('status', str(state))
        self.assertTrue(self.assert_notice(text).endswith('LOG: ' + job['log']))
        result = dict(detach.snapshot(state), wake='unavailable')
        with patch.object(detach, 'watch', return_value=result):
            text, _ = self.invoke('status', str(state), '--wake')
        self.assertTrue(self.assert_notice(text).endswith('wake: unavailable'))
        with patch.object(detach, 'overview', return_value=dict(runs=[result], workers=[])):
            overview, _ = self.invoke('status')
        self.assertEqual(len(overview.splitlines()), 2)
        self.assertTrue(overview.endswith('orche bug-report ' + rid + '\n'))
        self.assertNotIn(rid, self.invoke('status', str(state), '--json')[0])
        self.resolve.assert_not_called()
        with patch.object(api, 'run', side_effect=IndexError(PRIVATE)), \
                redirect_stdout(Stream()), redirect_stderr(Stream()):
            self.assertEqual(detach.child([json.dumps(job)]), 1)
        self.assertEqual(self.rows()[0]['error'], 'IndexError')
        self.assertNotIn(PRIVATE, self.records.read_text(encoding='utf-8'))

    def test_input_validation_and_expected_failures_have_no_hint(self):
        spec = self.root / 'bad.json'
        spec.write_text('{}', encoding='utf-8')
        for args in (('run-batch', str(spec), str(self.root / 'state')),
                     ('run', str(spec), str(self.root / 'state'), '-n')):
            err = StringIO()
            with redirect_stderr(err), self.assertRaises(SystemExit):
                cli.main(args)
            self.assertNotIn('bug-report', err.getvalue())
        for exc in (PermissionError(PRIVATE), ValueError(PRIVATE), profiles.ProfileError(PRIVATE),
                    api.WorkerFailedError(PRIVATE), api.ApiTimeoutError(PRIVATE)):
            with patch.object(api, 'ask', side_effect=exc):
                _, err = self.invoke('ask', 'codex', 'prompt', rc=api.classify_error(exc)[0])
            self.assertNotIn('bug-report', err)
        for func in (lambda *_: Event('ERROR', None), lambda *_: Capabilities(supports_resume=1),
                     lambda *_: profiles.resolve_profile('bad', profiles={'bad': {'args': 7}})):
            with patch.object(api, 'inspect', func):
                _, err = self.invoke('inspect', 'w', '--json', rc=2)
            self.assertNotIn('bug-report', err)
        self.assertFalse(self.records.exists())

    def test_print_failure_preserves_error(self):
        class BrokenStream(StringIO):
            def write(self, text):
                if 'NEXT:' in text:
                    raise OSError(PRIVATE)
                return super().write(text)

        with patch.object(api, 'ask', side_effect=KeyError('original')), redirect_stderr(BrokenStream()) as err:
            self.assertEqual(cli.main(['ask', 'codex', 'prompt']), 2)
        self.assertEqual(err.getvalue(), "ask: 'original'\n")

    def test_record_failure_preserves_error(self):
        with patch.object(reports, 'atomic_write_json', side_effect=OSError(PRIVATE)), \
                patch.object(api, 'ask', side_effect=KeyError('original')):
            out, err = self.invoke('ask', 'codex', 'prompt', rc=2)
        self.assertEqual((out, err), ('', "ask: 'original'\n"))
        self.assertFalse(self.records.exists())
