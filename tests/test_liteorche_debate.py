"""Fake-CLI tests for the minimal read-only debate command."""

from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
import json
import os
from pathlib import Path
import re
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
    import liteorche
    from liteorche import api, cli, steer
finally:
    sys.path.pop(0)

FAKE_CLI = '''#!__PYTHON__
import json
import os
import sys
import time

args = sys.argv[1:]
prompt = sys.stdin.read()
resume = args[args.index('--resume') + 1] if '--resume' in args else None
if '--session' in args:
    resume = args[args.index('--session') + 1]
token = os.environ.get('FAKE_TAG', 'X')
mode = os.environ.get('FAKE_MODE', 'ok')
log = os.environ.get('FAKE_LOG')
record = {'args': args, 'prompt': prompt, 'resume': resume,
          'pid': os.getpid(), 'token': token,
          'secret': os.environ.get('API_TOKEN', '')}
if log:
    with open(log, 'a', encoding='utf-8') as stream:
        stream.write(json.dumps(record) + '\\n')
if mode == 'sleep':
    time.sleep(60)
    sys.exit(1)
if mode == 'fail':
    sys.exit(3)
round2 = 'Other participants' in prompt
if mode == 'fail_round2' and round2:
    sys.exit(3)
if mode == 'fail_reuse_round2' and round2 and resume:
    sys.exit(3)
if mode == 'empty_reuse_round2' and round2 and resume:
    reply = ' '
elif mode == 'empty':
    reply = ' '
else:
    reply = token + (' R2 reply' if round2 else ' R1 answer')
    if 'New instruction' in prompt:
        reply = token + ' FOLLOWUP'
    if mode == 'agree' and round2:
        vote = 'yes' if token == 'ALPHA' or 'Round 4 task:' in prompt else (
            'no' if 'Round 2 task:' in prompt else 'yes!')
        reply += '\\nCONCLUDED: ' + vote
    secret = os.environ.get('API_TOKEN')
    if secret:
        reply += ' ' + secret
    if os.environ.get('FAKE_IDENTITY'):
        reply += ' ' + os.environ['FAKE_IDENTITY']
    if os.environ.get('FAKE_LONG'):
        reply += ' ' + 'x' * 3000
session = resume or ('sess-' + token)
pi_format = os.environ.get('FAKE_FORMAT') == 'pi'
if not os.environ.get('FAKE_NO_SESSION'):
    if pi_format:
        print(json.dumps({'type': 'session', 'id': session}), flush=True)
    else:
        print(json.dumps({'type': 'system', 'subtype': 'init',
                          'session_id': session}), flush=True)
hold = os.environ.get('FAKE_HOLD')
if hold and not resume:
    with open(os.path.join(hold, 'started-' + token), 'w', encoding='utf-8') as marker:
        marker.write('1')
    while not os.path.exists(os.path.join(hold, 'go')):
        time.sleep(0.02)
if pi_format:
    print(json.dumps({'type': 'message_end', 'message': {
        'role': 'assistant', 'content': [{'type': 'text', 'text': reply}]}}), flush=True)
    print(json.dumps({'type': 'agent_end', 'messages': [
        {'role': 'assistant', 'stopReason': 'stop'}]}), flush=True)
    sys.exit(0)
print(json.dumps({'type': 'assistant', 'message': {'content': [
    {'type': 'text', 'text': reply}]}}), flush=True)
print(json.dumps({'type': 'result', 'result': reply, 'is_error': False}), flush=True)
'''


@unittest.skipIf(os.name == 'nt', 'fake provider is a POSIX script')
class DebateCliTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.home = self.root / 'home'
        self.home.mkdir()
        env = patch.dict(os.environ, LITEORCHE_HOME=str(self.home))
        env.start()
        self.addCleanup(env.stop)
        self.log = self.root / 'calls.jsonl'
        self.fake = self.root / 'fake-cli'
        self.fake.write_text(FAKE_CLI.replace('__PYTHON__', sys.executable),
                             encoding='utf-8')
        self.fake.chmod(0o755)

    def profiles(self, entries):
        profiles = {}
        for name, extra in entries.items():
            env = {'FAKE_TAG': extra.get('token', name.upper()),
                   'FAKE_LOG': str(self.log)}
            for key in ('FAKE_MODE', 'FAKE_NO_SESSION', 'FAKE_LONG', 'FAKE_IDENTITY',
                        'FAKE_FORMAT', 'FAKE_HOLD'):
                if key in extra:
                    env[key] = extra[key]
            profiles[name] = {
                'provider': extra.get('provider', 'claude'),
                'executable': str(self.fake),
                'model': extra.get('model', 'model-' + name),
                'env': env,
            }
        (self.home / 'profiles.json').write_text(
            json.dumps({'profiles': profiles}), encoding='utf-8')

    def invoke(self, *args):
        out, err = StringIO(), StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            code = cli.main(list(args))
        return code, out.getvalue(), err.getvalue()

    def calls(self):
        if not self.log.exists():
            return []
        return [json.loads(line) for line in
                self.log.read_text(encoding='utf-8').splitlines() if line.strip()]

    def states(self, run_id):
        workers = self.home / 'runs' / run_id / 'workers'
        return {path.parent.name: json.loads(path.read_text(encoding='utf-8'))
                for path in workers.glob('*/state.json')}

    def assert_read_only(self, call):
        args = call['args']
        self.assertIn('--tools', args)
        self.assertEqual(args[args.index('--tools') + 1], 'Read,Grep,Glob')
        self.assertIn('--strict-mcp-config', args)
        self.assertIn('--permission-prompts', args)
        self.assertNotIn('--dangerously-skip-permissions', args)

    def test_round_limits_and_previous_answers(self):
        self.profiles({'alpha': {'token': 'TOKONE'}, 'beta': {'token': 'TOKTWO'}})
        config = self.home / 'profiles.json'
        doc = json.loads(config.read_text())
        doc['settings'] = {'debate_rounds': 1}
        config.write_text(json.dumps(doc))
        for value in (True, 0, 'until-pass', 1.5, '2', None):
            with self.assertRaisesRegex(api.InvalidRequestError, 'debate_rounds'):
                api.debate('Question?', ['alpha', 'beta'], rounds=value, cwd=self.root)
        self.assertFalse(self.calls())
        result = api.debate('Question?', ['alpha', 'beta'], cwd=self.root)
        self.assertEqual(len(result['rounds']), 1)
        self.assertEqual(len(self.calls()), 2)
        code, out, err = self.invoke('debate', '--rounds', '4', '--participants', 'alpha,beta',
                                     '-q', 'Question?', '--cwd', str(self.root), '--json')
        self.assertEqual(code, 0, out + err)
        self.assertEqual(len(json.loads(out)['result']['rounds']), 4)
        third = [c for c in self.calls() if 'Round 3 task:' in c['prompt']]
        self.assertEqual(len(third), 2)
        for call in third:
            self.assertIn('R2 reply', call['prompt'])
            self.assertNotIn('R1 answer', call['prompt'])

    def test_until_agreed_requires_every_final_vote(self):
        self.profiles({name: {'FAKE_MODE': 'agree'} for name in ('alpha', 'beta')})
        result = api.debate('Question?', ['alpha', 'beta'], rounds='until-agreed',
                            cwd=self.root, timeout=20)
        self.assertEqual(len(result['rounds']), 4)
        for index, call in enumerate(self.calls()):
            self.assertEqual('CONCLUDED: yes' in call['prompt'], index >= 2)

    def test_two_rounds_reuse_sessions_and_hide_identities(self):
        self.profiles({
            'alpha': {'token': 'TOKONE', 'model': 'model-one'},
            'beta': {'token': 'TOKTWO', 'model': 'model-two'},
        })
        code, out, err = self.invoke(
            'debate', '--run-id', 'rdeb1', '--participants', 'alpha,beta',
            '--question', 'What is X?', '--cwd', str(self.root),
            '--timeout', '30', '--json')
        self.assertEqual(code, 0, out + err)
        envelope = json.loads(out)
        self.assertEqual((envelope['ok'], envelope['command']), (True, 'debate'))
        result = envelope['result']
        self.assertEqual(result['labels'], {'A': 'alpha', 'B': 'beta'})
        self.assertEqual([r['round'] for r in result['rounds']], [1, 2])
        round1, round2 = result['rounds']
        self.assertEqual([a['label'] for a in round1['answers']], ['A', 'B'])
        self.assertEqual([a['label'] for a in round2['answers']], ['A', 'B'])
        self.assertEqual([a['reply'] for a in round1['answers']],
                         ['TOKONE R1 answer', 'TOKTWO R1 answer'])
        self.assertEqual([a['reply'] for a in round2['answers']],
                         ['TOKONE R2 reply', 'TOKTWO R2 reply'])
        for first, second in zip(round1['answers'], round2['answers']):
            self.assertFalse(first['reused_session'])
            self.assertTrue(second['reused_session'])
            self.assertEqual(second['worker_id'], first['worker_id'])
            self.assertEqual(set(second), {'label', 'reply', 'worker_id',
                                           'reused_session'})
        for round_entry in result['rounds']:
            for answer in round_entry['answers']:
                self.assertNotIn('profile', answer)
                self.assertNotIn('provider', answer)
                self.assertNotIn('model', answer)
        self.assertNotIn('claude', out)
        self.assertNotIn('model-one', out)
        self.assertNotIn('model-two', out)

        calls = self.calls()
        self.assertEqual(len(calls), 4)
        for call in calls:
            self.assert_read_only(call)
        second_round = [c for c in calls if 'Other participants' in c['prompt']]
        self.assertEqual(len(second_round), 2)
        for call in second_round:
            self.assertIsNotNone(call['resume'])
            self.assertIn('[B]' if call['token'] == 'TOKONE' else '[A]', call['prompt'])
            self.assertNotIn('alpha', call['prompt'])
            self.assertNotIn('beta', call['prompt'])
            self.assertNotIn('claude', call['prompt'])
            self.assertNotIn('model-one', call['prompt'])
            self.assertNotIn('model-two', call['prompt'])
        alpha_round2 = next(c for c in second_round if c['token'] == 'TOKONE')
        self.assertIn('TOKTWO R1 answer', alpha_round2['prompt'])
        self.assertNotIn('TOKONE R1 answer', alpha_round2['prompt'])
        self.assertNotIn('Question:', alpha_round2['prompt'])
        self.assertNotIn('Your round 1 answer:', alpha_round2['prompt'])
        states = self.states('rdeb1')
        self.assertEqual(len(states), 2)
        for state in states.values():
            self.assertEqual(state['status'], 'COMPLETED')
        for path in (self.home / 'runs' / 'rdeb1' / 'workers').glob(
                '*/archived.json'):
            self.assertTrue(path.is_file())

    def test_three_participants_fallback_evidence_pack(self):
        self.profiles({
            'alpha': {'token': 'TOKONE', 'model': 'model-one',
                      'FAKE_NO_SESSION': '1'},
            'beta': {'token': 'TOKTWO', 'model': 'model-two',
                     'FAKE_NO_SESSION': '1'},
            'gamma': {'token': 'TOKTHREE', 'model': 'model-three',
                      'FAKE_NO_SESSION': '1'},
        })
        code, out, err = self.invoke(
            'debate', '--run-id', 'rdeb2', '--participants',
            'alpha,beta,gamma', '--question', 'What is Y?',
            '--cwd', str(self.root), '--timeout', '30', '--json')
        self.assertEqual(code, 0, out + err)
        result = json.loads(out)['result']
        self.assertEqual(result['labels'],
                         {'A': 'alpha', 'B': 'beta', 'C': 'gamma'})
        round1, round2 = result['rounds']
        self.assertEqual([a['label'] for a in round1['answers']], ['A', 'B', 'C'])
        self.assertEqual([a['label'] for a in round2['answers']], ['A', 'B', 'C'])
        for first, second in zip(round1['answers'], round2['answers']):
            self.assertFalse(second['reused_session'])
            self.assertNotEqual(second['worker_id'], first['worker_id'])
        calls = self.calls()
        self.assertEqual(len(calls), 6)
        second_round = [c for c in calls if 'Other participants' in c['prompt']]
        self.assertEqual(len(second_round), 3)
        for call in second_round:
            self.assert_read_only(call)
            self.assertIsNone(call['resume'])
            self.assertIn('Question: What is Y?', call['prompt'])
            self.assertNotIn('alpha', call['prompt'])
            self.assertNotIn('beta', call['prompt'])
            self.assertNotIn('gamma', call['prompt'])
            self.assertNotIn('claude', call['prompt'])
            self.assertNotIn('model-one', call['prompt'])
        alpha_prompt = next(c for c in second_round
                            if c['token'] == 'TOKONE')['prompt']
        self.assertIn('TOKONE R1 answer', alpha_prompt)
        self.assertIn('TOKTWO R1 answer', alpha_prompt)
        self.assertIn('TOKTHREE R1 answer', alpha_prompt)
        self.assertIn('[B]', alpha_prompt)
        self.assertIn('[C]', alpha_prompt)
        self.assertEqual(len(self.states('rdeb2')), 6)

    def test_quorum_failure_and_partial_failure_continue(self):
        self.profiles({
            'alpha': {'token': 'TOKONE'},
            'beta': {'token': 'TOKTWO', 'FAKE_MODE': 'fail'},
        })
        code, out, err = self.invoke(
            'debate', '--run-id', 'rdeb3', '--participants', 'alpha,beta',
            '--question', 'Q?', '--cwd', str(self.root),
            '--timeout', '30', '--json')
        self.assertEqual(code, 1, out + err)
        envelope = json.loads(out)
        self.assertEqual((envelope['ok'], envelope['error']['code']),
                         (False, 'quorum_failed'))
        result = envelope['result']
        self.assertEqual(len(result['rounds']), 1)
        self.assertEqual([a['label'] for a in result['rounds'][0]['answers']], ['A'])
        self.assertEqual(result['rounds'][0]['failed'][0]['label'], 'B')

        self.log.unlink()
        self.profiles({
            'alpha': {'token': 'TOKONE'},
            'beta': {'token': 'TOKTWO', 'FAKE_MODE': 'fail'},
            'gamma': {'token': 'TOKTHREE'},
        })
        code, out, err = self.invoke(
            'debate', '--run-id', 'rdeb4', '--participants',
            'alpha,beta,gamma', '--question', 'Q?', '--cwd', str(self.root),
            '--timeout', '30', '--json')
        self.assertEqual(code, 0, out + err)
        result = json.loads(out)['result']
        self.assertEqual([a['label'] for a in result['rounds'][0]['answers']],
                         ['A', 'C'])
        self.assertEqual([a['label'] for a in result['rounds'][1]['answers']],
                         ['A', 'C'])
        calls = self.calls()
        self.assertEqual(len(calls), 5)
        self.assertEqual(len([c for c in calls if 'Other participants' in c['prompt']]), 2)

    def test_quorum_failure_in_round_two(self):
        self.profiles({
            'alpha': {'token': 'TOKONE'},
            'beta': {'token': 'TOKTWO', 'FAKE_MODE': 'fail_round2'},
        })
        code, out, err = self.invoke(
            'debate', '--run-id', 'rdeb5', '--participants', 'alpha,beta',
            '--question', 'Q?', '--cwd', str(self.root),
            '--timeout', '30', '--json')
        self.assertEqual(code, 1, out + err)
        envelope = json.loads(out)
        self.assertEqual(envelope['error']['code'], 'quorum_failed')
        self.assertEqual(len(envelope['result']['rounds']), 2)
        self.assertEqual([a['label'] for a in envelope['result']['rounds'][1]['answers']],
                         ['A'])

    def test_prompts_hide_identities_and_round1_answers_are_scrubbed(self):
        self.profiles({
            'alpha': {'token': 'TOKONE', 'model': 'model-one',
                      'FAKE_IDENTITY': 'alpha claude model-one'},
            'beta': {'token': 'TOKTWO', 'model': 'model-two',
                     'FAKE_IDENTITY': 'beta claude model-two'},
        })
        code, out, err = self.invoke(
            'debate', '--run-id', 'rdebident', '--participants', 'alpha,beta',
            '--question', 'Q?', '--cwd', str(self.root), '--timeout', '30',
            '--json')
        self.assertEqual(code, 0, out + err)
        calls = self.calls()
        self.assertEqual(len(calls), 4)
        for call in calls:
            self.assertIn('Do not reveal', call['prompt'])
        for call in (c for c in calls if 'Other participants' in c['prompt']):
            for hidden in ('alpha', 'beta', 'claude', 'model-one', 'model-two'):
                self.assertNotIn(hidden, call['prompt'])
            self.assertIn('[REDACTED]', call['prompt'])

    def test_reused_session_failure_or_empty_reply_retries_fresh_once(self):
        for index, mode in enumerate(('fail_reuse_round2', 'empty_reuse_round2'), 1):
            with self.subTest(mode=mode):
                if self.log.exists():
                    self.log.unlink()
                self.profiles({
                    'alpha': {'token': 'TOKONE', 'FAKE_MODE': mode},
                    'beta': {'token': 'TOKTWO'},
                })
                run_id = 'rdebretry%d' % index
                code, out, err = self.invoke(
                    'debate', '--run-id', run_id, '--participants', 'alpha,beta',
                    '--question', 'Q?', '--cwd', str(self.root),
                    '--timeout', '30', '--json')
                self.assertEqual(code, 0, out + err)
                result = json.loads(out)['result']
                round1, round2 = result['rounds']
                self.assertEqual([a['label'] for a in round2['answers']], ['A', 'B'])
                self.assertFalse(round2['answers'][0]['reused_session'])
                self.assertNotEqual(round2['answers'][0]['worker_id'],
                                    round1['answers'][0]['worker_id'])
                self.assertTrue(round2['answers'][1]['reused_session'])
                self.assertEqual(round2['answers'][1]['worker_id'],
                                 round1['answers'][1]['worker_id'])
                calls = self.calls()
                self.assertEqual(len(calls), 5)
                retry = [c for c in calls
                         if c['token'] == 'TOKONE' and c['resume'] is None
                         and 'Other participants' in c['prompt']]
                self.assertEqual(len(retry), 1)
                self.assertIn('Question: Q?', retry[0]['prompt'])
                self.assertIn('TOKONE R1 answer', retry[0]['prompt'])
                self.assertIn('TOKTWO R1 answer', retry[0]['prompt'])

    def test_zero_timeout_stops_before_launching_participants(self):
        self.profiles({
            'alpha': {'token': 'TOKONE'},
            'beta': {'token': 'TOKTWO'},
        })
        code, out, err = self.invoke(
            'debate', '--run-id', 'rdebzero', '--participants', 'alpha,beta',
            '--question', 'Q?', '--cwd', str(self.root), '--timeout', '0',
            '--json')
        self.assertEqual(code, 124, out + err)
        self.assertEqual(json.loads(out)['error']['code'], 'timeout')
        self.assertEqual(self.calls(), [])

    def test_rejects_unsupported_read_only_provider_before_launch(self):
        self.profiles({
            'alpha': {'token': 'TOKONE'},
            'gem': {'token': 'TOKGEM', 'provider': 'gemini'},
        })
        for participant, provider in (('gem', 'gemini'),):
            with self.subTest(provider=provider):
                code, out, err = self.invoke(
                    'debate', '--run-id', 'rdeb6', '--participants',
                    'alpha,' + participant, '--question', 'Q?',
                    '--cwd', str(self.root), '--timeout', '30', '--json')
                self.assertEqual(code, 2, out + err)
                envelope = json.loads(out)
                self.assertEqual(envelope['error']['code'], 'invalid_request')
                self.assertIn('Cannot enforce read-only mode for ' + provider,
                              envelope['error']['message'])
                self.assertFalse(self.log.exists())
        for argv in (
                ['debate', '--run-id', 'rdeb6', '--participants', 'alpha',
                 '--question', 'Q?', '--cwd', str(self.root), '--json'],
                ['debate', '--run-id', 'rdeb6', '--participants',
                 'alpha,beta,gamma,delta', '--question', 'Q?', '--json'],
                ['debate', '--run-id', 'rdeb6', '--question', 'Q?', '--json']):
            with self.subTest(argv=argv):
                code, out, err = self.invoke(*argv)
                self.assertEqual(code, 2, out + err)
                self.assertEqual(json.loads(out)['error']['code'], 'invalid_request'
                                 if '--participants' in argv else 'usage')
                self.assertFalse(self.log.exists())

    def test_timeout_cancels_all_workers(self):
        self.profiles({
            'alpha': {'token': 'TOKONE', 'FAKE_MODE': 'sleep'},
            'beta': {'token': 'TOKTWO', 'FAKE_MODE': 'sleep'},
        })
        code, out, err = self.invoke(
            'debate', '--run-id', 'rdebto', '--participants', 'alpha,beta',
            '--question', 'Q?', '--cwd', str(self.root),
            '--timeout', '2', '--json')
        self.assertEqual(code, 124, out + err)
        envelope = json.loads(out)
        self.assertEqual(envelope['error']['code'], 'timeout')
        self.assertEqual(envelope['result']['run_id'], 'rdebto')
        states = self.states('rdebto')
        self.assertEqual(len(states), 2)
        for state in states.values():
            self.assertEqual(state['status'], 'CANCELLED')
        pids = [call['pid'] for call in self.calls()]
        self.assertEqual(len(pids), 2)
        deadline = time.monotonic() + 3
        while time.monotonic() < deadline:
            if all(not self.alive(pid) for pid in pids):
                break
            time.sleep(0.05)
        self.assertFalse(any(self.alive(pid) for pid in pids))

    def alive(self, pid):
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return False
        except PermissionError:
            return True
        return True

    def test_api_debate_callable_twice_in_a_row(self):
        self.profiles({
            'alpha': {'token': 'TOKONE'},
            'beta': {'token': 'TOKTWO'},
        })
        first = liteorche.debate(
            'Q?', ['alpha', 'beta'], run_id='rdebapi1', cwd=str(self.root), timeout=30)
        self.assertTrue(callable(liteorche.debate))
        second = liteorche.debate(
            'Q?', ['alpha', 'beta'], run_id='rdebapi2', cwd=str(self.root), timeout=30)
        self.assertEqual(first['run_id'], 'rdebapi1')
        self.assertEqual(second['run_id'], 'rdebapi2')
        self.assertEqual([r['round'] for r in second['rounds']], [1, 2])
        self.assertEqual([a['label'] for a in second['rounds'][1]['answers']],
                         ['A', 'B'])

    def test_pi_participant_hides_identity_without_breaking_paths_or_words(self):
        self.profiles({
            'alpha': {'token': 'TOKONE', 'provider': 'pi',
                      'model': 'model-alpha', 'FAKE_FORMAT': 'pi',
                      'FAKE_IDENTITY': 'api.py:12 pipeline compile CLAUDE.md '
                                       'providers/pi.py pi'},
            'beta': {'token': 'TOKTWO'},
        })
        code, out, err = self.invoke(
            'debate', '--run-id', 'rdebpi', '--participants', 'alpha,beta',
            '--question', 'Q?', '--cwd', str(self.root), '--timeout', '30', '--json')
        self.assertEqual(code, 0, out + err)
        second_round = [call for call in self.calls()
                        if 'Other participants' in call['prompt']]
        self.assertEqual(len(second_round), 2)
        for call in second_round:
            receives_pi = call['token'] == 'TOKTWO' or call['resume'] is None
            for kept in ('api.py:12', 'pipeline', 'compile', 'CLAUDE.md',
                         'providers/pi.py'):
                self.assertEqual(kept in call['prompt'], receives_pi)
            without_paths = re.sub(r'\S+\.\w+(?::\d+)?', '', call['prompt'])
            self.assertIsNone(re.search(r'(?<![A-Za-z0-9])pi(?![A-Za-z0-9])',
                                        without_paths))
            self.assertNotIn('model-alpha', call['prompt'])
            self.assertNotIn('alpha', call['prompt'])
            if receives_pi:
                self.assertIn('[REDACTED]', call['prompt'])

    def test_hide_identities_simple_rule_table(self):
        from liteorche import _debate
        cases = [
            (['gemini-2.5-pro'], 'I am gemini-2.5-pro here', 'I am [REDACTED] here'),
            (['gpt-5.1-codex'], 'model gpt-5.1-codex used', 'model [REDACTED] used'),
            (['gpt-5.5'], 'openai/gpt-5.5', 'openai/[REDACTED]'),
            (['openai/gpt-5.5'], 'openai/gpt-5.5', '[REDACTED]'),
            (['gpt-5.4-mini'], 'use gpt-5.4-mini', 'use [REDACTED]'),
            (['pi'], 'pi', '[REDACTED]'),
            (['pi'], 'api.py:12', 'api.py:12'),
            (['pi'], 'pipeline', 'pipeline'),
            (['pi'], '/src/providers/pi.py:10', '/src/providers/pi.py:10'),
            (['claude'], 'CLAUDE.md:3', 'CLAUDE.md:3'),
            (['claude'], 'claude', '[REDACTED]'),
            (['pi'], 'my_pi pi2', 'my_pi pi2'),
            (['pi'], '(pi)', '([REDACTED])'),
            (['pi/gemini-2.5-pro'], 'pi/gemini-2.5-pro', '[REDACTED]'),
        ]
        for terms, text, expected in cases:
            with self.subTest(terms=terms, text=text):
                self.assertEqual(_debate._hide_identities(text, terms), expected)

    def test_interrupt_before_state_file_cancels_started_worker(self):
        self.profiles({
            'alpha': {'token': 'TOKONE'},
            'beta': {'token': 'TOKTWO'},
        })
        from liteorche import _debate
        from liteorche import runtime as rt
        from liteorche.supervisor import process_start_time
        proc = subprocess.Popen(
            [sys.executable, '-c', 'import time; time.sleep(60)'],
            start_new_session=True)
        self.addCleanup(lambda: (proc.poll() is None and proc.kill()))
        self.addCleanup(lambda: proc.wait(timeout=5))
        worker_id = 'wdelay'

        def delayed_dispatch(run_id, spec, prompt, row, save, reuse=None, **kwargs):
            row['worker_id'] = worker_id
            save()

            def write_later():
                time.sleep(0.4)
                store = rt.WorkerStore(
                    None, run_id, worker_id, home=kwargs.get('home'),
                    env=kwargs.get('runtime_env'))
                lock = rt.acquire_lock(store.lock_path, blocking=True)
                try:
                    store.write_state({
                        'status': rt.RUNNING, 'attempt_id': 'a1',
                        'pid': proc.pid,
                        'pid_start_time': process_start_time(proc.pid),
                    })
                    deadline = time.monotonic() + 5
                    while proc.poll() is None and time.monotonic() < deadline:
                        time.sleep(0.05)
                finally:
                    lock.close()

            threading.Thread(target=write_later, daemon=True).start()
            raise KeyboardInterrupt()

        with patch.object(_debate.engine, 'dispatch', side_effect=delayed_dispatch):
            with self.assertRaises(KeyboardInterrupt):
                liteorche.debate('Q?', ['alpha', 'beta'], run_id='rdebint',
                                 cwd=str(self.root), timeout=30)
        deadline = time.monotonic() + 3
        while time.monotonic() < deadline and self.alive(proc.pid):
            time.sleep(.05)
        self.assertFalse(self.alive(proc.pid))
        self.assertEqual(self.states('rdebint')[worker_id]['status'], 'CANCELLED')

    def test_interrupt_during_reused_round_two_cancels_new_attempt(self):
        self.profiles({
            'alpha': {'token': 'TOKONE'},
            'beta': {'token': 'TOKTWO'},
        })
        from liteorche import _debate
        from liteorche import runtime as rt
        from liteorche.supervisor import process_start_time
        proc = subprocess.Popen(
            [sys.executable, '-c', 'import time; time.sleep(60)'],
            start_new_session=True)
        self.addCleanup(lambda: (proc.poll() is None and proc.kill()))
        self.addCleanup(lambda: proc.wait(timeout=5))
        real_dispatch = _debate.engine.dispatch

        def interrupting_dispatch(run_id, spec, prompt, row, save, reuse=None, **kwargs):
            if reuse is None:
                return real_dispatch(run_id, spec, prompt, row, save, **kwargs)
            row['worker_id'] = reuse
            row['attempt_id'] = 'new-attempt'
            save()

            def write_later():
                time.sleep(0.4)
                store = rt.WorkerStore(
                    None, run_id, reuse, home=kwargs.get('home'),
                    env=kwargs.get('runtime_env'))
                lock = rt.acquire_lock(store.lock_path, blocking=True)
                try:
                    store.write_state({
                        'status': rt.RUNNING, 'attempt_id': 'new-attempt',
                        'pid': proc.pid,
                        'pid_start_time': process_start_time(proc.pid),
                    })
                    deadline = time.monotonic() + 5
                    while proc.poll() is None and time.monotonic() < deadline:
                        time.sleep(0.05)
                finally:
                    lock.close()

            threading.Thread(target=write_later, daemon=True).start()
            raise KeyboardInterrupt()

        with patch.object(_debate.engine, 'dispatch', side_effect=interrupting_dispatch):
            with self.assertRaises(KeyboardInterrupt):
                liteorche.debate('Q?', ['alpha', 'beta'], run_id='rdebreuseint',
                                 cwd=str(self.root), timeout=30)
        deadline = time.monotonic() + 3
        while time.monotonic() < deadline and self.alive(proc.pid):
            time.sleep(.05)
        self.assertFalse(self.alive(proc.pid))
        states = self.states('rdebreuseint')
        self.assertTrue(any(state.get('attempt_id') == 'new-attempt' and
                            state.get('status') == 'CANCELLED'
                            for state in states.values()))

    def test_api_redacts_secrets_and_text_caps_output(self):
        self.profiles({
            'alpha': {'token': 'TOKONE', 'FAKE_LONG': '1'},
            'beta': {'token': 'TOKTWO', 'FAKE_LONG': '1'},
        })
        secret = 'very-secret-token-123'
        result = liteorche.debate(
            'Q?', ['alpha', 'beta'], run_id='rdebsec', cwd=str(self.root),
            timeout=30, env={'LITEORCHE_HOME': str(self.home), 'API_TOKEN': secret})
        text = json.dumps(result)
        self.assertNotIn(secret, text)
        self.assertIn('[REDACTED]', result['rounds'][0]['answers'][0]['reply'])
        self.assertGreater(len(result['rounds'][0]['answers'][0]['reply']), 2048)
        round2_prompts = [call['prompt'] for call in self.calls()
                          if 'Other participants' in call['prompt']]
        self.assertEqual(len(round2_prompts), 2)
        for prompt in round2_prompts:
            self.assertNotIn(secret, prompt)
            self.assertIn('[REDACTED]', prompt)

        code, out, err = self.invoke(
            'debate', '--run-id', 'rdebtxt', '--participants', 'alpha,beta',
            '--question', 'Q?', '--cwd', str(self.root),
            '--timeout', '30')
        self.assertEqual(code, 0, out + err)
        self.assertEqual(out.count('[truncated; full log:'), 4)
        self.assertIn('Round 1', out)
        self.assertIn('Round 2', out)
        self.assertIn('Labels: A=alpha, B=beta', out)
        for line in out.splitlines():
            self.assertLessEqual(len(line.encode('utf-8')), 2048)


    def _worker_with_tag(self, run_id, tag):
        workers = self.home / 'runs' / run_id / 'workers'
        for state_path in workers.glob('*/state.json'):
            state = json.loads(state_path.read_text(encoding='utf-8'))
            if not state.get('session_id'):
                continue
            configs = list(state_path.parent.glob('launch-*.json'))
            if configs:
                launch = json.loads(configs[0].read_text(encoding='utf-8'))
                if launch.get('model') == 'model-' + tag.lower():
                    return state_path.parent.name
        return None

    def test_ask_steer_continues_same_session_without_cancelling(self):
        hold = self.root / 'hold-ask'
        hold.mkdir()
        self.profiles({'alpha': {'token': 'ALPHA', 'FAKE_HOLD': str(hold)}})
        result = {}
        thread = threading.Thread(target=lambda: result.update(
            ask=api.ask('Question?', provider='alpha', run_id='rask', cwd=self.root, timeout=20)))
        thread.start()
        try:
            deadline = time.monotonic() + 10
            while time.monotonic() < deadline:
                if (hold / 'started-ALPHA').exists():
                    worker = self._worker_with_tag('rask', 'ALPHA')
                    if worker:
                        break
                time.sleep(0.02)
            else:
                self.fail('ask worker did not start')
            steered = {}
            steer_thread = threading.Thread(target=lambda: steered.update(
                item=steer.request_steer(worker, 'NEW INSTRUCTION')))
            steer_thread.start()
            time.sleep(0.2)
            (hold / 'go').write_text('1')
            steer_thread.join(timeout=10)
            self.assertFalse(steer_thread.is_alive())
        finally:
            (hold / 'go').write_text('1')
            thread.join(timeout=10)
        self.assertFalse(thread.is_alive())
        self.assertEqual(steered['item']['delivery'], 'delivered')
        self.assertEqual(result['ask']['reply'], 'ALPHA FOLLOWUP')
        calls = self.calls()
        self.assertEqual(len(calls), 2)
        self.assertIsNone(calls[0]['resume'])
        self.assertEqual(calls[1]['resume'], 'sess-ALPHA')
        self.assertIn('NEW INSTRUCTION', calls[1]['prompt'])

    def test_debate_steer_continues_same_session_without_cancelling(self):
        hold = self.root / 'hold-debate'
        hold.mkdir()
        self.profiles({'alpha': {'token': 'ALPHA', 'FAKE_HOLD': str(hold)},
                       'beta': {'token': 'BETA'}})
        result = {}
        thread = threading.Thread(target=lambda: result.update(
            debate=api.debate('Question?', ['alpha', 'beta'], run_id='rdeb', cwd=self.root,
                              rounds=1, timeout=20)))
        thread.start()
        try:
            deadline = time.monotonic() + 10
            while time.monotonic() < deadline:
                if (hold / 'started-ALPHA').exists():
                    worker = self._worker_with_tag('rdeb', 'ALPHA')
                    if worker:
                        break
                time.sleep(0.02)
            else:
                self.fail('debate worker did not start')
            steered = {}
            steer_thread = threading.Thread(target=lambda: steered.update(
                item=steer.request_steer(worker, 'NEW INSTRUCTION')))
            steer_thread.start()
            time.sleep(0.2)
            (hold / 'go').write_text('1')
            steer_thread.join(timeout=10)
            self.assertFalse(steer_thread.is_alive())
        finally:
            (hold / 'go').write_text('1')
            thread.join(timeout=10)
        self.assertFalse(thread.is_alive())
        self.assertEqual(steered['item']['delivery'], 'delivered')
        answers = {a['label']: a['reply'] for a in result['debate']['rounds'][0]['answers']}
        self.assertEqual(answers, {'A': 'ALPHA FOLLOWUP', 'B': 'BETA R1 answer'})
        alpha_calls = [c for c in self.calls() if c['token'] == 'ALPHA']
        self.assertEqual(len(alpha_calls), 2)
        self.assertIsNone(alpha_calls[0]['resume'])
        self.assertEqual(alpha_calls[1]['resume'], 'sess-ALPHA')
        self.assertIn('NEW INSTRUCTION', alpha_calls[1]['prompt'])


if __name__ == '__main__':
    unittest.main()
