"""Session guard contracts and opt-in installs in disposable homes."""

from contextlib import redirect_stderr, redirect_stdout
from io import BytesIO, StringIO, TextIOWrapper
import json
import os
from pathlib import Path
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

SCRIPTS = Path(__file__).resolve().parents[1] / 'skills' / 'orche-lite' / 'scripts'
sys.path.insert(0, str(SCRIPTS))
try:
    from liteorche import cli, hook_guard, hooks
finally:
    sys.path.pop(0)

TOOLS = {
    'claude': ('Agent', 'Task', 'TeamCreate'),
    'codex': ('spawn_agent', 'collaborationspawn_agent'),
    'agy': ('invoke_subagent', 'define_subagent', 'swarm', 'run_workflow'),
    'pi': ('subagent', 'spawn_agent', 'Agent', 'Task', 'Explore', 'swarm', 'run_workflow'),
}
ALLOWED = ('Bash', 'TaskCreate', 'Read', 'mcp__example__Agent', 'mcp__spawn_agent',
           'AgentInfo', 'agent', 'respawn_agent', 'swarm_status', 'run_workflow_extra')
PROMPTS = {
    '/orche-lite': 'activate', '$orche-lite': 'activate', '/orche-lite task': 'activate',
    '  /orche-lite task  ': 'activate', 'mention /orche-lite': 'none',
    '/orche-literal': 'none', '$orche-lite-extra': 'none', '/orche-lite help': 'noop',
    '/orche-lite 도움말': 'noop', '$orche-lite HELP': 'noop', '/orche-lite --off': 'deactivate',
    '/orche-lite --off task': 'activate', '/orche-lite help me': 'activate',
}
REASON = ('/orche-lite is active. Use orche workers or send /orche-lite --off '
          'to disable the guard in this session.')
WORKER = 'An orche worker cannot start nested agents. Return to the coordinator.'


class IsolatedHome(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.home = self.root / 'app data'
        self.node = shutil.which('node')
        env = dict(HOME=str(self.root), USERPROFILE=str(self.root), PATH='',
                   LITEORCHE_HOME=str(self.home), CLAUDE_CONFIG_DIR=str(self.root / 'claude'),
                   CODEX_HOME=str(self.root / 'codex'), PI_CODING_AGENT_DIR=str(self.root / 'pi'),
                   TEMP=str(self.root), TMP=str(self.root), TMPDIR=str(self.root))
        if os.name == 'nt':
            env['SYSTEMROOT'] = os.environ['SYSTEMROOT']
        isolated = patch.dict(os.environ, env, clear=True)
        isolated.start()
        self.addCleanup(isolated.stop)
        self.addCleanup(os.chdir, Path.cwd())
        os.chdir(self.root)
        for name in TOOLS:
            self.assertIn(self.root, hooks.target(name).resolve().parents)


class GuardTests(IsolatedHome):
    def event(self, name, event, value, session='first', **extra):
        if name == 'agy':
            payload = {'conversationId': session}
            if event == 'prompt':
                payload['lastUserInput'] = value
            else:
                payload['toolCall'] = {'name': value}
        else:
            payload = {'session_id': session, 'prompt' if event == 'prompt' else 'tool_name': value}
        return hook_guard.handle_event(name, event, dict(payload, **extra))

    def test_activation_and_exact_tools(self):
        for name, tools in TOOLS.items():
            with self.subTest(name=name):
                self.assertEqual(hook_guard.BLOCKED_TOOLS[name], set(tools))
                for text, expected in PROMPTS.items():
                    self.assertEqual(hook_guard.classify_prompt(text, name), expected, text)
                    self.event(name, 'prompt', text, text)
                    self.assertEqual(bool(self.event(name, 'pre-tool', tools[0], text)),
                                     expected == 'activate', text)
                self.event(name, 'prompt', '/orche-lite')
                for text in ('/orche-lite help', '/orche-lite 도움말', 'ordinary text'):
                    self.event(name, 'prompt', text)
                    self.assertTrue(self.event(name, 'pre-tool', tools[0]))
                for tool in tools + ALLOWED:
                    self.assertEqual(bool(self.event(name, 'pre-tool', tool)), tool in tools, tool)
                    if name != 'pi':
                        self.assertEqual(bool(re.search(hooks.MATCHERS[name], tool)), tool in tools)
                self.event(name, 'prompt', '/orche-lite --off')
                self.assertEqual(self.event(name, 'pre-tool', tools[0]), {})
                with patch.dict(os.environ, LITEORCHE_WORKER='1'):
                    for session in ('first', 'never-active'):
                        self.assertTrue(self.event(name, 'pre-tool', tools[0], session))
                        self.assertEqual(self.event(name, 'pre-tool', 'Bash', session), {})
        self.event('agy', 'prompt', '/orche-lite', invocationNum=1)
        self.assertEqual(self.event('agy', 'pre-tool', 'swarm'), {})

    def test_standalone_json_and_exit_codes(self):
        def run(name, event, payload):
            result = subprocess.run([sys.executable, hook_guard.__file__, '--orche-lite-guard-hook',
                                     '--harness', name, '--event', event], input=payload,
                                    capture_output=True, text=True, timeout=15)
            self.assertEqual(result.returncode, 0, result.stderr)
            return json.loads(result.stdout)

        for name in ('claude', 'codex', 'agy'):
            with self.subTest(name=name):
                tool = TOOLS[name][0]
                if name == 'agy':
                    prompt = {'conversationId': 'one', 'lastUserInput': '/orche-lite', 'invocationNum': 0}
                    call = {'conversationId': 'one', 'toolCall': {'name': tool}}
                else:
                    prompt = {'session_id': 'one', 'prompt': '/orche-lite'}
                    call = {'session_id': 'one', 'tool_name': tool}
                request = json.dumps(call)
                self.assertEqual(run(name, 'pre-tool', request), {})
                self.assertEqual(run(name, 'prompt', json.dumps(prompt)), {})
                self.assertEqual(run(name, 'pre-tool', '{bad json'), {})
                self.assertEqual(run(name, 'pre-tool', request.replace(tool, 'Read')), {})
                for worker, reason in [('0', REASON), ('1', WORKER)]:
                    expected = ({'decision': 'deny', 'reason': reason} if name == 'agy' else
                                {'hookSpecificOutput': {'hookEventName': 'PreToolUse',
                                                        'permissionDecision': 'deny',
                                                        'permissionDecisionReason': reason}})
                    with patch.dict(os.environ, LITEORCHE_WORKER=worker):
                        self.assertEqual(run(name, 'pre-tool', request), expected)

    def test_resume_refresh_prune_and_privacy(self):
        start, day = 1700000000, 86400
        markers = self.home / 'state' / 'hook-sessions'
        with patch.object(hook_guard.time, 'time', return_value=start) as clock:
            self.event('claude', 'prompt', '/orche-lite private text')
            marker, = markers.glob('*.json')
            self.assertRegex(marker.name, r'^[a-f0-9]{64}\.json$')
            self.assertEqual(json.loads(marker.read_bytes()), {'updated_at': start})
            self.assertEqual(self.event('claude', 'pre-tool', 'Agent', 'second'), {})
            self.assertEqual(self.event('codex', 'pre-tool', 'spawn_agent'), {})
            self.event('claude', 'prompt', '/orche-lite', 'second')
            clock.return_value += 29 * day
            self.assertTrue(self.event('claude', 'pre-tool', 'Agent'))
            self.event('claude', 'prompt', 'another private prompt')
            self.assertEqual(json.loads(marker.read_bytes()), {'updated_at': start + 29 * day})
            clock.return_value += day
            self.event('claude', 'prompt', '/orche-lite', 'third')
            self.assertTrue(self.event('claude', 'pre-tool', 'Agent', 'second'))
            clock.return_value += 1
            self.event('claude', 'prompt', '/orche-lite', 'third')
            self.assertEqual(self.event('claude', 'pre-tool', 'Agent', 'second'), {})
            self.assertTrue(self.event('claude', 'pre-tool', 'Agent'))

    def test_pi_shared_fixtures(self):
        prompts = dict(PROMPTS, **{'/skill:orche-lite task': 'activate',
                                  '/skill:orche-lite 도움말': 'noop',
                                  '/skill:orche-lite --off': 'deactivate'})
        for text, expected in prompts.items():
            self.assertEqual(hook_guard.classify_prompt(text, 'pi'), expected)
        source = hooks.SOURCE.read_text(encoding='utf-8')
        names = re.search(r'const BLOCKED = new Set\((\[.*?\])\)', source)
        self.assertIsNotNone(names)
        self.assertEqual(set(json.loads(names[1])), set(TOOLS['pi']))
        for marker in (r'/^(?:\/orche-lite|\$orche-lite|\/skill:orche-lite)(?=\s|$)/',
                       'rest === "--off"', 'rest === "help"', 'rest === "도움말"',
                       'LITEORCHE_WORKER', '"orche-lite-guard"', '"session_start"', '"tool_call"'):
            self.assertIn(marker, source)
        if not self.node:
            return
        # Node versions without native TypeScript support use the structure checks above.
        script = '''
const strip = require('node:module').stripTypeScriptTypes;
if (!strip) process.exit(0);
const { source, prompts, tools, allowed } = JSON.parse(require('fs').readFileSync(0, 'utf8'));
const assert = require('assert').strict;
(async () => {
    const mod = await import('data:text/javascript;base64,' + Buffer.from(strip(source)).toString('base64'));
    for (const [text, action] of Object.entries(prompts)) assert.equal(mod.classifyPrompt(text), action);
    const handlers = {}, entries = [];
    mod.default({on: (key, fn) => handlers[key] = fn,
                 appendEntry: (customType, data) => entries.push({customType, data})});
    const blocked = toolName => !!handlers.tool_call({toolName})?.block;
    assert(!blocked('Agent'));
    handlers.input({text: '/skill:orche-lite task'});
    assert(tools.every(blocked));
    assert(!allowed.some(blocked));
    handlers.session_start({reason: 'new'}, {});
    assert(!blocked('Agent'));
    const ctx = {sessionManager: {getBranch: () => entries}};
    handlers.session_start({reason: 'resume'}, ctx);
    assert(blocked('Agent'));
    handlers.input({text: '/orche-lite help'});
    assert(blocked('Agent'));
    handlers.session_switch({}, {sessionManager: {getBranch: () => []}});
    assert(!blocked('Agent'));
    handlers.session_switch({}, ctx);
    assert(blocked('Agent'));
    handlers.input({text: '/orche-lite --off'});
    assert(!blocked('Agent'));
    handlers.session_start({reason: 'resume'}, ctx);
    assert(!blocked('Agent'));
    process.env.LITEORCHE_WORKER = '1';
    assert(tools.every(blocked));
    assert(!allowed.some(blocked));
})().catch(error => { console.error(error); process.exitCode = 1; });
'''
        data = dict(source=source, prompts=prompts, tools=TOOLS['pi'], allowed=ALLOWED)
        result = subprocess.run([self.node, '-e', script], input=json.dumps(data),
                                text=True, capture_output=True, timeout=15)
        self.assertEqual(result.returncode, 0, result.stderr)


class InstallerTests(IsolatedHome):
    def invoke(self, *args, code=0):
        output = StringIO()
        with redirect_stdout(output), redirect_stderr(output):
            result = cli.main(list(args))
        self.assertEqual(result, code, output.getvalue())
        return output.getvalue()

    def test_codex_install_notices_are_utf8_on_cp1252_stdout(self):
        with TextIOWrapper(BytesIO(), encoding='cp1252') as stream, redirect_stdout(stream):
            self.assertEqual(cli.main(['hooks', 'install', '--harness', 'codex']), 0)
            stream.flush()
            lines = stream.buffer.getvalue().decode('utf-8').splitlines()
        self.assertIn('codex guard hooks installed:', lines[-3])
        self.assertIn('NOTICE: (ko) Codex에서 /hooks', lines[-2])
        self.assertIn('NOTICE: (en) Run /hooks in Codex', lines[-1])

    def test_round_trip_preserves_user_hooks_even_on_update(self):
        for name in TOOLS:
            with self.subTest(name=name):
                path = hooks.target(name)
                path.parent.mkdir(parents=True, exist_ok=True)
                user = {'theme': 'dark', 'hooks': {'PreToolUse': [
                    {'matcher': 'Read', 'hooks': [{'type': 'command', 'command': 'user-hook'}]}]}}
                if name == 'pi':
                    sibling = path.with_name('other.ts')
                    sibling.write_bytes(b'// User extension.\n')
                else:
                    path.write_text(json.dumps(user), encoding='utf-8')
                self.assertEqual(hooks.status(name), 'missing')
                hooks.manage(name, 'install')
                installed = path.read_bytes()
                self.assertEqual(hooks.status(name), 'installed')
                hooks.manage(name, 'install')
                self.assertEqual(path.read_bytes(), installed)
                if name == 'pi':
                    self.assertEqual(installed.partition(b'\n')[2], hooks.SOURCE.read_bytes())
                    path.write_bytes(hooks._with_header(b'// Earlier version.\n'))
                else:
                    doc = json.loads(installed)
                    self.assertEqual(doc['theme'], user['theme'])
                    self.assertEqual(doc['hooks']['PreToolUse'][0], user['hooks']['PreToolUse'][0])
                    path.write_bytes(installed.replace(b'hook_guard.py', b'older_guard.py'))
                self.assertEqual(hooks.status(name), 'outdated')
                hooks.manage(name, 'install')
                self.assertEqual(path.read_bytes(), installed)
                hooks.manage(name, 'remove')
                self.assertEqual(hooks.status(name), 'missing')
                if name == 'pi':
                    self.assertFalse(path.exists())
                    self.assertEqual(sibling.read_bytes(), b'// User extension.\n')
                else:
                    self.assertEqual(json.loads(path.read_bytes()), user)

    def assert_refused(self, name, message):
        path = hooks.target(name)
        before = path.read_bytes()
        self.assertEqual(hooks.status(name), 'modified')
        for action in ('install', 'remove'):
            with self.assertRaisesRegex(ValueError, message):
                hooks.manage(name, action)
            self.assertEqual(path.read_bytes(), before)

    def test_modified_and_invalid_configs(self):
        for name in TOOLS:
            with self.subTest(name=name):
                hooks.manage(name, 'install')
                path = hooks.target(name)
                if name == 'pi':
                    path.write_bytes(path.read_bytes() + b'// User edit.\n')
                else:
                    path.write_bytes(path.read_bytes().replace(b'pre-tool', b'other-event'))
                self.assert_refused(name, 'Refusing to change modified')
                if name != 'pi':
                    for data in (b'{', b'[]', b'{"key":1,"key":2}', b'{"value":NaN}'):
                        path.write_bytes(data)
                        self.assert_refused(name, 'Expecting|Expected|Duplicate|Invalid')

    def test_symlinks_refused(self):
        original = self.root / 'user.json'
        original.write_bytes(b'{}')
        for name in TOOLS:
            path = hooks.target(name)
            path.parent.mkdir(parents=True, exist_ok=True)
            try:
                path.symlink_to(original)
            except OSError as exc:
                self.skipTest(str(exc))
            self.assert_refused(name, 'symlink')
            self.assertTrue(path.is_symlink())
            self.assertEqual(original.read_bytes(), b'{}')

    def test_command_quoting(self):
        for windows, base in [(True, r'C:\Program Files'), (False, '/test space')]:
            paths = dict(executable=base + '/python', script=base + '/guard script.py')
            command = hooks.build_command('codex', 'prompt', windows=windows, **paths)
            args = list(paths.values()) + ['--orche-lite-guard-hook', '--harness', 'codex', '--event', 'prompt']
            if windows:
                self.assertEqual(command, ' '.join(f'"{arg}"' for arg in args))
            else:
                self.assertEqual(shlex.split(command), args)
            for key in paths:
                for char in '''"'`$%!;&|<>()^\n\r\0''':
                    with self.subTest(windows=windows, key=key, char=char):
                        with self.assertRaisesRegex(ValueError, 'Unsafe shell character'):
                            hooks.build_command('codex', 'prompt', windows=windows,
                                                **dict(paths, **{key: base + char}))

    def test_codex_windows_approval_is_manual(self):
        path = hooks.target('codex')
        # Simulate Windows in the installer only, not in pathlib or tempfile.
        with patch.object(hooks, 'os', wraps=os) as platform:
            platform.name = 'nt'
            message = hooks.manage('codex', 'install')
        notices = message.splitlines()[-2:]
        for lang, line in zip(('ko', 'en'), notices):
            self.assertTrue(line.startswith(f'NOTICE: ({lang}) '))
            for text in ('Codex', 'orche-lite', 'ChatGPT', 'codex', '/hooks'):
                self.assertIn(text, line)
        self.assertIn('run codex in a terminal and enter /hooks once', notices[-1])
        self.assertIn('approve', message)
        self.assertFalse(path.with_name('config.toml').exists())
        self.assertNotIn(b'trusted_hash', path.read_bytes())
        groups = json.loads(path.read_bytes())['hooks']
        for event in ('UserPromptSubmit', 'PreToolUse'):
            handler = groups[event][0]['hooks'][0]
            self.assertEqual(handler['commandWindows'], handler['command'])
            self.assertTrue(handler['command'].startswith('"'))

    def test_cli_arguments_json_and_dry_run(self):
        for action in ('install', 'remove'):
            self.assertIn('--harness is required', self.invoke('hooks', action, code=2))
        self.invoke('hooks', 'install', '--harness', 'all', '--dry-run')
        self.invoke('hooks', 'skip', '--dry-run')
        self.assertEqual(list(self.root.iterdir()), [])
        status = json.loads(self.invoke('hooks', 'status', '--json'))
        self.assertEqual(status['result'], dict.fromkeys(TOOLS, 'missing'))
        self.assertIn('/hooks', self.invoke('hooks', 'install', '--harness', 'codex'))
        path = hooks.target('codex')
        installed = path.read_bytes()
        self.invoke('hooks', 'remove', '--harness', 'codex', '--dry-run')
        self.assertEqual(path.read_bytes(), installed)
        for state in ('installed', 'outdated'):
            with patch.object(hooks, 'status', return_value=state):
                args = ('hooks', 'status', '--harness', 'codex')
                text = self.invoke(*args)
                self.assertIn('codex: ' + state, text)
                self.assertIn('ChatGPT desktop app', text)
                self.assertIn('`codex` -> `/hooks`', text)
                self.assertEqual(json.loads(self.invoke(*args, '--json'))['result'], {'codex': state})
        self.invoke('hooks', 'remove', '--harness', 'codex')
        self.assertEqual(hooks.status('codex'), 'missing')

    def test_doctor_and_profile_hints(self):
        self.home.mkdir()
        config = {'permissions': 'ask', 'profiles': {'claude': {'provider': 'claude'}}}
        (self.home / 'profiles.json').write_text(json.dumps(config), encoding='utf-8')
        command = 'orche setup 4-8'
        with patch.object(cli, 'detect_cli', side_effect=lambda name: name == 'claude'):
            doctor = self.invoke('doctor')
            self.assertIn('Guard hooks:', doctor)
            for name in TOOLS:
                self.assertIn(name + ': missing', doctor)
            self.assertRegex(self.invoke('profiles'), 'HINT: .*' + command)
            with patch.dict(os.environ, LITEORCHE_WORKER='1'):
                self.assertNotIn(command, self.invoke('profiles'))
            self.invoke('hooks', 'install', '--harness', 'claude')
            self.assertNotIn(command, self.invoke('profiles'))
            path = hooks.target('claude')
            path.write_bytes(path.read_bytes().replace(b'hook_guard.py', b'older_guard.py'))
            self.assertRegex(self.invoke('profiles'), 'HINT: .*' + command)
            self.invoke('hooks', 'skip')
            self.assertNotIn(command, self.invoke('profiles'))

    def test_max_usage_95_does_not_raise_normal_limit(self):
        entry = dict(status='ok', provider='codex', label='5h', remaining_percent=8)
        with patch.object(cli.usage, 'load_and_run_usage_probes', return_value=[entry]):
            guard = cli.engine.launch_guard(home=self.home, max_usage=95)
            with self.assertRaisesRegex(ValueError, '92% used, limit 90%'):
                guard('codex', self.root)


if __name__ == '__main__':
    unittest.main()
