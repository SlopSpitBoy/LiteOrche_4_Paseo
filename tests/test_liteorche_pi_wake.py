"""Pi coordinator wake tests. No Pi process or user configuration is needed."""

from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

SCRIPTS = Path(__file__).resolve().parents[1] / 'skills' / 'orche-lite' / 'scripts'
sys.path.insert(0, str(SCRIPTS))
try:
    from liteorche import cli, detach, pi_wake, platform_compat, wake
finally:
    sys.path.pop(0)


class PiWakeTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name).resolve()
        self.node = shutil.which('node')
        self.bash = shutil.which('bash')
        home = str(self.home)
        env = dict(HOME=home, USERPROFILE=home, PATH='', TEMP=home, TMP=home, TMPDIR=home)
        if os.name == 'nt':
            env['SYSTEMROOT'] = os.environ['SYSTEMROOT']
        isolated = patch.dict(os.environ, env, clear=True)
        isolated.start()
        self.addCleanup(isolated.stop)
        self.addCleanup(os.chdir, Path.cwd())
        os.chdir(self.home)
        detect = patch.object(cli, 'detect_cli', side_effect=lambda name: name == 'pi')
        self.detect = detect.start()
        self.addCleanup(detect.stop)
        self.target = self.home / '.pi' / 'agent' / 'extensions' / 'orche-lite-wake.ts'
        self.signal = self.home / 'signal'

    def invoke(self, *args, code=0):
        output = StringIO()
        with redirect_stdout(output), redirect_stderr(output):
            result = cli.main(list(args))
        self.assertEqual(result, code, output.getvalue())
        return output.getvalue()

    def test_coordinator_hints_and_worker(self):
        self.invoke('init', '--parallel', 'off', '--permissions', 'bypass')
        self.invoke('hooks', 'skip')  # Isolate Pi wake hints from the optional guard prompt.
        hint = self.invoke('profiles')
        normal = hint.partition('HINT:')[0]
        self.assertIn('setup 4-7', hint)
        os.environ['PI_CODING_AGENT'] = 'true'
        self.assertEqual(self.invoke('profiles'), hint)
        self.assertTrue(hint.startswith(normal + 'HINT:'))
        self.assertEqual(hint.count('HINT:'), 1)
        self.assertNotIn('init --pi-wake', hint)
        self.assertFalse(self.target.parent.exists())
        worker = cli.profiles.resolve_profile('pi')['env']
        with patch.dict(os.environ, platform_compat.clean_env(worker)):
            self.assertEqual(self.invoke('profiles'), normal)
        self.invoke('init', '--pi-wake', 'install')
        self.assertEqual(self.invoke('profiles'), normal)
        self.target.write_bytes(pi_wake._with_header(b'// Old.\n'))
        self.assertIn('outdated', self.invoke('profiles'))
        self.target.write_bytes(b'// Local file.\n')
        self.assertEqual(self.invoke('profiles'), normal)

    def test_pi_wake_hint_matrix(self):
        self.invoke('init', '--parallel', 'off', '--permissions', 'bypass')
        config = self.home / '.liteorche' / 'profiles.json'
        for in_pi, saved, detected, worker, eligible in (
                (True, False, False, False, True), (False, True, True, False, True),
                (False, True, False, False, False), (False, False, True, False, False),
                (True, True, True, True, False), (False, True, True, True, False)):
            self.detect.side_effect = lambda name: detected and name == 'pi'
            os.environ['PI_CODING_AGENT'] = 'true' if in_pi else ''
            os.environ['LITEORCHE_WORKER'] = '1' if worker else ''
            for state in ('missing', 'outdated', 'installed', 'modified', 'declined'):
                with self.subTest(in_pi=in_pi, saved=saved, detected=detected, worker=worker, state=state):
                    config.write_text(json.dumps({
                        'profiles': {'review': {'provider': 'pi'}} if saved else {},
                        'permissions': 'bypass',
                        'settings': {'skip_pi_wake': state == 'declined'}}))
                    with patch.object(pi_wake, 'status', return_value='missing' if state == 'declined' else state):
                        output = self.invoke('profiles')
                    if not eligible or state not in ('missing', 'outdated'):
                        self.assertNotIn('HINT: Pi wake', output)
                        continue
                    self.assertIn('HINT: Pi wake ' + state, output)
                    self.assertEqual('--pi-wake install' in output, state == 'outdated')
                    self.assertNotIn('--pi-wake skip', output)
                    self.assertEqual('setup 4-7' in output, state == 'missing')
                    self.assertEqual('/reload' in output, state == 'outdated')

    def test_profile_reset_pi_steering_flow(self):
        config = self.home / '.liteorche' / 'profiles.json'
        config.parent.mkdir(parents=True, exist_ok=True)
        config.write_text(json.dumps({
            'profiles': {'claude': {'provider': 'claude'}},
            'permissions': 'bypass',
            'settings': {}}))
        self.detect.side_effect = lambda name: name == 'pi'
        self.assertIn('--pi-wake install', self.invoke('init', '-n'))
        skipped = self.invoke('set', '--role', 'review=claude:opus',
                              '--pi-wake', 'skip', '--lang', 'en')
        self.assertNotIn('Pi steering has been installed', skipped)
        self.assertTrue(json.loads(config.read_text())['settings']['skip_pi_wake'])
        self.assertNotIn('--pi-wake install', self.invoke('init', '-n'))
        installed = self.invoke('set', '--role', 'review=claude:opus',
                                '--pi-wake', 'install', '--lang', 'en')
        self.assertIn('Pi steering has been installed', installed)
        self.assertTrue(self.target.is_file())
        self.assertNotIn('--pi-wake install', self.invoke('init', '-n'))

    def test_wake_skip_and_install(self):
        os.environ['PI_CODING_AGENT'] = 'true'
        config = self.home / '.liteorche' / 'profiles.json'
        self.assertIn('Would skip', self.invoke('init', '--pi-wake', 'skip', '-n'))
        self.assertFalse(config.exists())
        self.invoke('init', '--pi-wake', 'skip', '--permissions', 'bypass')
        self.assertTrue(json.loads(config.read_text())['settings']['skip_pi_wake'])
        self.assertNotIn('--pi-wake', self.invoke('profiles'))
        self.assertNotIn('--pi-wake', self.invoke('init', '-n'))
        self.invoke('init', '--pi-wake', 'install', '-n')
        self.assertNotIn('--pi-wake', self.invoke('profiles'))
        self.invoke('init', '--pi-wake', 'install')
        self.invoke('init', '--pi-wake', 'remove')
        self.assertIn('setup 4-7', self.invoke('profiles'))

    def test_opt_in_update_and_remove(self):
        self.assertEqual(self.invoke('init', '-n').count('--pi-wake install'), 1)
        self.assertIn('Pi wake extension: missing', self.invoke('doctor', code=1))
        self.assertIn('Would install', self.invoke('init', '--pi-wake', 'install', '-n'))
        self.assertFalse(self.target.parent.exists())
        out = self.invoke('init', '--pi-wake', 'install')
        self.assertIn('/reload', out)
        self.assertIn('new session', out)
        current = self.target.read_bytes()
        self.assertEqual(current.partition(b'\n')[2], pi_wake.SOURCE.read_bytes())
        self.assertNotIn('--pi-wake install', self.invoke('init', '-n'))
        self.assertIn('Pi wake extension: installed', self.invoke('doctor', code=1))
        old = pi_wake._with_header(b'// Previous extension.\n')
        self.target.write_bytes(old)
        self.assertIn('Pi wake extension: outdated', self.invoke('doctor', code=1))
        self.assertIn('Would update', self.invoke('init', '--pi-wake', 'install', '-n'))
        self.assertEqual(self.target.read_bytes(), old)
        self.assertIn('/reload', self.invoke('init', '--pi-wake', 'install'))
        self.assertEqual(self.target.read_bytes(), current)
        self.assertIn('Would remove', self.invoke('init', '--pi-wake', 'remove', '-n'))
        self.assertEqual(self.target.read_bytes(), current)
        self.invoke('init', '--pi-wake', 'remove')
        self.assertFalse(self.target.exists())

    def test_custom_configuration_and_modified_file(self):
        config = self.home / 'other'
        os.environ['PI_CODING_AGENT_DIR'] = str(config)
        self.invoke('init', '--permissions', 'ask')
        self.assertFalse(config.exists())
        self.invoke('init', '--pi-wake', 'install')
        self.assertFalse(self.target.exists())
        target = config / 'extensions' / self.target.name
        modified = target.read_bytes() + b'// Local edits.\n'
        target.write_bytes(modified)
        self.assertIn('Pi wake extension: modified', self.invoke('doctor'))
        for action in ('install', 'remove'):
            self.assertIn('modified', self.invoke('init', '--pi-wake', action, code=2))
            self.assertEqual(target.read_bytes(), modified)

    def test_symlink_target_refused(self):
        self.target.parent.mkdir(parents=True)
        other = self.home / 'other.ts'
        other.write_bytes(pi_wake._with_header(b'// Old.\n'))
        try:
            self.target.symlink_to(other)
        except OSError as exc:
            self.skipTest(str(exc))
        for action in ('install', 'remove'):
            self.assertIn('symlink', self.invoke('init', '--pi-wake', action, code=2))
            self.assertTrue(self.target.is_symlink())
        self.assertTrue(other.exists())

    def test_pi_missing(self):
        self.detect.side_effect = None
        self.detect.return_value = None
        self.assertNotIn('--pi-wake', self.invoke('init', '-n'))
        self.assertNotIn('Pi wake extension', self.invoke('doctor', code=1))
        self.assertIn('Pi not detected', self.invoke('init', '--pi-wake', 'install', code=2))
        self.assertFalse(self.target.parent.exists())
        os.environ['PI_CODING_AGENT'] = 'true'
        config = self.home / '.liteorche' / 'profiles.json'
        config.parent.mkdir(parents=True, exist_ok=True)
        config.write_text(json.dumps({'profiles': {}, 'permissions': 'bypass', 'settings': {}}))
        self.assertIn('setup 4-7', self.invoke('profiles'))
        self.assertIn('/reload', self.invoke('init', '--pi-wake', 'install'))

    def publish(self, pending):
        self.signal.write_text(json.dumps(dict(pid=os.getpid(), pending=pending)))
        os.environ[wake.PI_WAKE_ENV] = str(self.signal)

    def watch(self, seconds=2):
        running = dict(status='running', running=True, steps=[], steer=[], launch_id='one')
        with patch.object(detach, 'snapshot', side_effect=lambda *_: running.copy()):
            return detach.watch(self.home / 'state', seconds, wakeable=True)

    def test_steering_before_and_during_wait(self):
        with patch.object(wake, 'Detector', side_effect=AssertionError), \
                patch.object(time, 'sleep', side_effect=lambda _: self.publish(True)) as sleep:
            self.publish(True)
            result = self.watch()
            self.assertEqual((result['wake'], result['next']), ('early', detach.WOKE))
            sleep.assert_not_called()
            self.publish(False)
            self.assertEqual(self.watch()['wake'], 'early')
            sleep.assert_called_once_with(.2)

    def test_windows_signal_permission_retry(self):
        self.publish(True)
        with self.signal.open('rb') as stream, \
                patch.object(wake, 'Path', return_value=self.signal), \
                patch.object(os, 'name', 'nt'), \
                patch.object(wake, '_pid_alive', return_value=True), \
                patch.object(Path, 'open', side_effect=[PermissionError, stream]), \
                patch.object(time, 'sleep') as sleep:
            self.assertIs(wake.pi_pending(), True)
            sleep.assert_called_once_with(0.02)

    def test_windows_signal_permission_fallback(self):
        self.publish(True)
        with patch.object(wake, 'Path', return_value=self.signal), \
                patch.object(os, 'name', 'nt'), \
                patch.object(Path, 'open', side_effect=PermissionError) as read, \
                patch.object(time, 'sleep') as sleep:
            self.assertIsNone(wake.pi_pending())
            self.assertEqual(read.call_count, 3)
            self.assertEqual(sleep.call_count, 2)

    def test_quiet_pi_wait_keeps_cap(self):
        self.publish(False)
        with patch.object(wake, 'Detector', side_effect=AssertionError), \
                patch.object(time, 'monotonic', side_effect=[0, 269.875, 270]), \
                patch.object(time, 'sleep') as sleep:
            self.assertIsNone(self.watch(900)['wake'])
            sleep.assert_called_once_with(.125)

    def test_missing_invalid_stale_and_dead_owner_fall_back(self):
        def fallback():
            with patch.object(wake, 'Detector') as detector:
                detector.return_value.pause.return_value = 'input'
                self.assertEqual(self.watch()['wake'], 'early')
                detector.assert_called_once_with()

        fallback()
        os.environ[wake.PI_WAKE_ENV] = str(self.signal)
        fallback()
        self.signal.write_bytes(b'bad')
        fallback()
        self.publish('false')
        fallback()
        self.publish(True)
        os.utime(self.signal, (1, 1))
        fallback()
        self.publish(True)
        with patch.object(wake, '_pid_alive', return_value=False):
            fallback()
        self.publish(False)
        with patch.object(time, 'sleep', side_effect=lambda _: self.signal.unlink()):
            fallback()

    def test_worker_environment(self):
        self.publish(False)
        self.assertNotIn(wake.PI_WAKE_ENV, platform_compat.clean_env())
        env = platform_compat.clean_env({wake.PI_WAKE_ENV: 'override'})
        self.assertNotIn(wake.PI_WAKE_ENV, env)
        self.assertEqual(os.environ[wake.PI_WAKE_ENV], str(self.signal))

    def run_extension(self, script):
        if not self.node:
            self.skipTest('Node unavailable')
        command = [self.node, '--experimental-strip-types', '--input-type=module', '-e']
        probe = self.home / 'probe.ts'
        probe.write_text('const x: number = 1;')
        if subprocess.run(command + ['await import("./probe.ts")'], capture_output=True).returncode:
            self.skipTest('TypeScript stripping unavailable')
        self.invoke('init', '--pi-wake', 'install')
        result = subprocess.run(command + [script, self.target.as_uri(), self.bash or ''],
                                capture_output=True, text=True, timeout=12)
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_windows_bash_steering(self):
        package = self.home / 'node_modules' / '@earendil-works' / 'pi-coding-agent'
        package.mkdir(parents=True)
        (package / 'package.json').write_text('{"type":"module","main":"index.js"}')
        (package / 'index.js').write_text('''
import { spawn } from 'node:child_process';
import { setTimeout as delay } from 'node:timers/promises';
export function createLocalBashOperations() {
    return { async exec(command, cwd, { onData, signal }) {
        if (command.includes('pending')) await delay(300); // Pi checks cwd before spawn.
        return new Promise((resolve, reject) => {
            const child = spawn(process.execPath, ['-e', command], { cwd, signal });
            child.once('spawn', () => globalThis.started.push(command));
            child.stdout.on('data', onData);
            child.stderr.on('data', onData);
            child.on('error', reject);
            child.on('close', exitCode => resolve({ exitCode }));
        });
    } };
}
export function createBashToolDefinition(cwd, { operations }) {
    return { execute: (command, options) => operations.exec(command, cwd, options) };
}
''')
        self.run_extension(r'''
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { setTimeout as delay } from 'node:timers/promises';
Object.defineProperty(process, 'platform', { value: 'win32' });
globalThis.started = [];
const { default: extension } = await import(process.argv[1]);
const handlers = {};
let bash, queued = false;
await extension({ on: (n, f) => handlers[n] = f, registerTool: t => bash = t });
handlers.session_start({}, { hasPendingMessages: () => queued });
const controller = new AbortController();
function run(command) {
    let output = '';
    const result = bash.execute(command, { signal: controller.signal, onData: data => output += data });
    return { result, output: () => output };
}
const normal = run('console.log("normal"); process.exitCode = 7');
assert.equal((await normal.result).exitCode, 7);
assert.equal(normal.output(), 'normal\n');
const command = `setTimeout(() => { console.error('survived'); process.exitCode = 23 }, 1500)`;
const running = run(`console.log('before'); ${command}`);
for (let i = 0; i < 100 && !running.output(); i++) await delay(20);
assert.equal(running.output(), 'before\n');
queued = true;
const start = performance.now();
handlers.input({ streamingBehavior: 'steer' });
const silent = command + ' // pending';
const pending = run(silent);
const parallel = run(command);
for (const call of [running, pending, parallel]) {
    assert.equal((await call.result).exitCode, 0);
    if (call === pending) assert(started.includes(silent));
    assert(performance.now() - start < 1000);
    assert(!call.output().includes('PID'));
    const [, path] = call.output().match(/Command still running\. Full output and final exit code: (.*)/);
    assert(!path.includes('\\'));
    assert(!readFileSync(path, 'utf8').includes('survived'));
    call.path = path;
}
controller.abort();
handlers.session_shutdown();
for (const call of [running, pending, parallel]) {
    const log = () => readFileSync(call.path, 'utf8');
    for (let i = 0; i < 150 && !log().includes('Exit code:'); i++) await delay(25);
    assert.equal(log(), (call === running ? 'before\n' : '') + 'survived\n\nExit code: 23\n');
    assert(!call.output().includes('survived'));
}
''')

    @unittest.skipIf(os.name == 'nt', 'Unix shell PID assertions')
    def test_bash_steering(self):
        if not self.bash:
            self.skipTest('Bash unavailable')
        # Supply just the Pi backend interface. Execute actual shell processes.
        package = self.home / 'node_modules' / '@earendil-works' / 'pi-coding-agent'
        package.mkdir(parents=True)
        (package / 'package.json').write_text('{"type":"module","main":"index.js"}')
        (package / 'index.js').write_text('''
import { spawn } from 'node:child_process';
export function createLocalBashOperations() {
    return { exec: (command, cwd, { onData, signal, timeout }) => new Promise((resolve, reject) => {
        const child = spawn(process.argv[2], ['-c', command], { cwd, signal });
        const timer = timeout && setTimeout(() => child.kill(), timeout * 1000);
        child.stdout.on('data', onData);
        child.stderr.on('data', onData);
        child.on('error', reject);
        child.on('close', code => {
            clearTimeout(timer);
            if (code === null) reject(new Error('timeout'));
            else resolve({ exitCode: code });
        });
    }) };
}
export function createBashToolDefinition(cwd, { operations }) {
    return { name: 'bash', execute: (input, options) => operations.exec(input.command, cwd, options) };
}
''')
        self.run_extension(r'''
import assert from 'node:assert/strict';
import { readFileSync, readdirSync } from 'node:fs';
import { setTimeout as delay } from 'node:timers/promises';
const { default: extension } = await import(process.argv[1]);
const handlers = {};
let bash, queued = false;
await extension({ on: (n, f) => handlers[n] = f, registerTool: t => bash = t });
assert.equal(bash.name, 'bash');
const emit = (name, event = {}) => handlers[name](event, { hasPendingMessages: () => queued });
emit('session_start');
function run(command, options = {}) {
    const event = { toolName: 'bash', input: { command: 'exit 99' } };
    emit('tool_call', event);
    event.input.command = command; // A later handler rewrites the command.
    let output = '';
    const result = bash.execute(event.input, { onData: chunk => output += chunk, ...options });
    return { result, output: () => output };
}
const sleep = '"' + process.execPath + '" -e "setTimeout(()=>{}, 1800)"';
const normal = run('printf hello; ' + sleep + '; printf world >&2; exit 7');
await delay(250);
assert.equal(normal.output(), 'hello');
emit('input', { streamingBehavior: 'followUp' });
queued = true;
assert.equal((await normal.result).exitCode, 7);
assert.equal(normal.output(), 'helloworld');
assert(!readdirSync('.').some(n => n.startsWith('orche-bash-')));
queued = false;
emit('tool_call');
const abort = new AbortController();
const cancelled = run('exec ' + sleep, { signal: abort.signal });
abort.abort();
await assert.rejects(cancelled.result, { name: 'AbortError' });
await assert.rejects(run('exec ' + sleep, { timeout: 0.1 }).result, /timeout/);
const controller = new AbortController();
const long = run('echo $$; ' + sleep + '; echo survived; exit 23', { signal: controller.signal });
await delay(200);
const start = performance.now();
emit('input', { streamingBehavior: 'steer', text: 'private' });
queued = true;
await long.result;
const pending = run('echo $$; ' + sleep + '; echo survived; exit 23');
await pending.result;
assert(performance.now() - start < 1000);
controller.abort(); // A returned tool must no longer own the process.
emit('session_shutdown');
for (const call of [long, pending]) {
    const output = call.output();
    const [, pid, path] = output.match(/still running \(PID (\d+)\).*: (.*)/);
    process.kill(Number(pid), 0);
    assert(!readFileSync(path, 'utf8').includes('survived'));
}
await delay(2200);
for (const call of [long, pending]) {
    const [, pid, path] = call.output().match(/still running \(PID (\d+)\).*: (.*)/);
    assert.equal(readFileSync(path, 'utf8'), `${pid}\nsurvived\n\nExit code: 23\n`);
    assert(!call.output().includes('survived'));
}
''')

    def test_extension_with_fake_pi(self):
        self.run_extension('''
import assert from 'node:assert/strict';
import fs, { existsSync, readFileSync } from 'node:fs';
import { syncBuiltinESMExports } from 'node:module';
import { setTimeout as delay } from 'node:timers/promises';
const { default: extension } = await import(process.argv[1]);
const handlers = {};
let queued = false;
const ctx = { hasPendingMessages: () => queued, signal: { aborted: false } };
extension({ on: (name, handler) => { handlers[name] = handler; } });
const emit = (name, event = {}) => handlers[name](event, ctx);
const input = streamingBehavior => {
    assert.equal(emit('input', { streamingBehavior, text: 'private' }), undefined);
};
const signal = () => process.env.LITEORCHE_PI_WAKE;
const check = pending => assert.deepEqual(JSON.parse(readFileSync(signal())), { pid: process.pid, pending });
emit('session_start');
const first = signal();
input(undefined);
check(false);
queued = true;
input('followUp');
await delay(350);
check(false);
queued = false;
emit('message_start', { message: { role: 'user' } });
check(false);
queued = true;
input('steer');
input('steer');
await delay(350);
check(true);
emit('message_start', { message: { role: 'user' } });
check(true);
queued = false;
emit('message_start', { message: { role: 'user' } });
check(false);
input('steer');  // Handled elsewhere.
check(true);
emit('turn_end');
emit('message_start', { message: { role: 'assistant' } });
check(false);
// Direct RPC queue changes bypass input events.
queued = true;
await delay(350);
check(true);
queued = false;
await delay(350);
check(false);
queued = true;
emit('tool_call');
check(true);
queued = false;
emit('tool_call');
check(false);
const rename = fs.renameSync;
fs.renameSync = () => { throw new Error('Signal is open for reading'); };
syncBuiltinESMExports();
input('steer');
assert.equal(signal(), first);
check(false);  // The last good signal survived the failed replacement.
fs.renameSync = rename;
syncBuiltinESMExports();
await delay(350);
emit('tool_call');
check(true);  // Retried while a later input handler is still running.
queued = true;
emit('tool_call');
check(true);
queued = false;  // Dequeued before the grace period expires.
emit('tool_call');
check(false);
input('steer');  // Handled by a later extension; nothing queued.
await delay(1300);
check(false);
queued = true;
input('steer');
ctx.signal.aborted = true;
await delay(350);
check(false);
emit('session_shutdown', { reason: 'reload' });
assert.equal(signal(), undefined);
assert(!existsSync(first));
emit('session_start', { reason: 'reload' });
assert.notEqual(signal(), first);
check(false);
emit('session_shutdown');
''')
