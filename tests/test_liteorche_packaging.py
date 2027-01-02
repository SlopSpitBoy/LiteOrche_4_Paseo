"""Packaging checks and out-of-tree wheel/editable install smoke tests."""

import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import unittest

REPO = Path(__file__).resolve().parents[1]
SCRIPTS = REPO / 'skills' / 'orche-lite' / 'scripts'
HELPER = SCRIPTS / 'orche_helper.py'


def parse_sections(text):
    sections = {}
    current = None
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith('#'):
            continue
        if line.startswith('[') and line.endswith(']'):
            current = line[1:-1].strip()
            sections.setdefault(current, {})
            continue
        if current is not None and '=' in line:
            key, value = line.split('=', 1)
            sections[current][key.strip()] = value.strip()
    return sections


def parse_string(value):
    if value.startswith('"') and value.endswith('"'):
        return json.loads(value)
    return value


def parse_list(value):
    parsed = json.loads(value)
    if not isinstance(parsed, list):
        raise AssertionError('expected TOML array: %r' % value)
    return parsed


def parse_inline_text(value):
    match = re.search(r'text\s*=\s*"([^"]*)"', value)
    if not match:
        raise AssertionError('expected inline license table: %r' % value)
    return match.group(1)


class PyprojectTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.text = (REPO / 'pyproject.toml').read_text(encoding='utf-8')
        cls.sections = parse_sections(cls.text)

    def test_build_system(self):
        build = self.sections['build-system']
        self.assertIn('setuptools>=61.0', parse_list(build['requires']))
        self.assertEqual(parse_string(build['build-backend']), 'setuptools.build_meta')

    def test_project_metadata(self):
        project = self.sections['project']
        self.assertEqual(parse_string(project['name']), 'liteorche')
        self.assertEqual(parse_string(project['version']), '0.4.5')
        self.assertTrue(parse_string(project['description']))
        self.assertEqual(parse_string(project['readme']), 'README.md')
        self.assertEqual(parse_string(project['requires-python']), '>=3.9')
        self.assertEqual(parse_list(project['dependencies']), [])
        license_text = parse_inline_text(project['license'])
        self.assertEqual(license_text, 'MIT')
        self.assertIn('MIT License', (REPO / 'LICENSE').read_text(encoding='utf-8'))

    def test_entry_point_and_package_discovery(self):
        scripts = self.sections['project.scripts']
        for name in ('orche', 'liteorche'):
            self.assertEqual(parse_string(scripts[name]), 'liteorche.cli:main')
        find = self.sections['tool.setuptools.packages.find']
        self.assertEqual(parse_list(find['where']), ['skills/orche-lite/scripts'])
        self.assertEqual(parse_list(find['include']), ['liteorche*'])
        self.assertTrue((SCRIPTS / 'liteorche' / '__init__.py').is_file())

    def test_source_version_matches_pyproject(self):
        init_text = (SCRIPTS / 'liteorche' / '__init__.py').read_text(encoding='utf-8')
        self.assertIn('__version__ = "0.4.5"', init_text)


class ExistingEntryPointTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.outside = Path(tmp.name).resolve()
        self.env = os.environ.copy()
        self.env.pop('PYTHONPATH', None)
        self.env['PYTHONDONTWRITEBYTECODE'] = '1'

    def test_helper_script_runs_outside_repo(self):
        result = subprocess.run(
            [sys.executable, str(HELPER), '--help'],
            cwd=str(self.outside), env=self.env, capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn('doctor', result.stdout)

    def test_module_invocation_runs_outside_repo(self):
        env = dict(self.env, PYTHONPATH=str(SCRIPTS))
        result = subprocess.run(
            [sys.executable, '-m', 'liteorche', '--help'],
            cwd=str(self.outside), env=env, capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn('doctor', result.stdout)


class SkillInvocationPolicyTests(unittest.TestCase):
    def test_handoff_anytime_on_request_or_once_on_full_success(self):
        skill = (REPO / 'skills' / 'handoff-lite' / 'SKILL.md').read_text(encoding='utf-8')
        self.assertNotIn('disable-model-invocation: true', skill)
        self.assertNotIn('Manual invocation only.', skill)
        self.assertIn('세션 정리해줘', skill)
        self.assertIn('honor requests anytime', skill)
        self.assertIn('once when the entire requested orchestration succeeds', skill)
        self.assertIn('Never on a worker, step, batch, review, retry, ongoing work, failure, pending approval, question, solo task, setup, help or `--off`', skill)
        self.assertIn('`orche cleanup RUN_ID`', skill)
        self.assertIn('omitting it scans all runs', skill)
        self.assertNotIn('wc -l', skill)
        self.assertIn('skip a duplicate automatic snapshot', skill)
        self.assertIn('`Active: <run_id>` line with `Completed: <run_id>`', skill)
        self.assertIn('Manual requests always refresh current state', skill)
        self.assertIn('Do not delete plans, reset notes, archive or stop workers, change Git state or merge', skill)
        self.assertNotIn('Never start on your own.', skill)
        self.assertIn('if they agree, do the handoff right away', skill)
        meta = (REPO / 'skills' / 'handoff-lite' / 'agents' / 'openai.yaml').read_text(encoding='utf-8')
        self.assertIn('allow_implicit_invocation: true', meta)

    def test_handoff_close_reference_ships_with_skill(self):
        folder = REPO / 'skills' / 'handoff-lite'
        files = {p.relative_to(folder).as_posix() for p in folder.rglob('*')
                 if p.is_file() and not p.name.startswith('.')}
        self.assertEqual(files, {'SKILL.md', 'close.md', 'agents/openai.yaml'})
        skill = (folder / 'SKILL.md').read_text(encoding='utf-8')
        close = (folder / 'close.md').read_text(encoding='utf-8')
        self.assertIn('[close.md](close.md)', skill)
        self.assertNotIn('Never close automatically', skill)
        self.assertIn('decide directly from task state without asking', skill)
        self.assertIn('never assume `main`', close)
        self.assertIn('**Never delete the branch folder.**', close)
        self.assertIn('A close request is not Git approval', close)
        approved = close.split('### Merge approved', 1)[1]
        order = [approved.index(text) for text in (
            '`git merge <target>`', 'History (always required)',
            'If none covers this close, write a new record',
            'merge the branch `BACKLOG.md`', 'merge the branch `DEAD_ENDS.md`',
            'Reread each destination',
            'Without a verified history record for this close, do not continue',
            'delete `workflow/branches/<slug>/`', 'one approved closing commit',
            '`git merge --ff-only <branch>`')]
        self.assertEqual(order, sorted(order))
        for doc in (skill, close):
            self.assertNotRegex(doc, r'(?i)(?:/(?:Users|home)/|~/\.agents|[a-z]:\\Users\\)')
        for name in ('SKILL.md', 'reference.md'):
            doc = (REPO / 'skills' / 'orche-lite' / name).read_text(encoding='utf-8')
            self.assertIn('except during an explicitly approved `handoff-lite` close', doc)

    def test_exclusive_worker_delegation_docs(self):
        folder = REPO / 'skills' / 'orche-lite'
        skill = (folder / 'SKILL.md').read_text(encoding='utf-8')
        ref = (folder / 'reference.md').read_text(encoding='utf-8')
        guide = (REPO / 'docs' / 'guide.md').read_text(encoding='utf-8')
        opening, start = skill.split('## Ordered Workflow (0 -> 1 -> 2 -> 3 -> 4 -> 5)', 1)
        rule = opening.split('Read from [reference.md]', 1)[0]
        self.assertIn('Workers only (hard rule)', rule)
        self.assertIn('Never invoke host-native subagents', rule)
        for tool in ('Explore', 'Agent', 'Task', 'invoke_subagent', 'spawn_agent', 'swarm', 'run_workflow'):
            self.assertIn('`' + tool + '`', rule)
        self.assertNotIn('Prefer built-in execution', skill)
        self.assertNotIn('Prefer built-in commands', guide)
        dispatch = start.split('### 3. Dispatch', 1)[1].split('### 4.', 1)[0]
        self.assertRegex(dispatch, r'exploration.*`orche ask`.*`Candidates light`')
        ask = ref.split('## ask, debate', 1)[1].split('## ', 1)[0]
        self.assertIn('orche ask PROVIDER/MODEL -q "@FILE"', ask)
        self.assertIn('`provider/model` verbatim from `Candidates`', ask)
        self.assertIn("exclusively through `orche` CLI workers, not the host CLI's built-in subagents", guide)
        self.assertLessEqual(len(skill.splitlines()), 90)
        for doc in (ref, guide):
            self.assertIn('ChatGPT desktop app', doc)
            self.assertIn('enter `/hooks` once', doc)
        for doc in (skill, ref, guide):
            self.assertIn('HINT: Guard hooks: ask with orche setup 4-8', doc)
            self.assertIn('`orche setup 4-8` before briefing', doc)
            self.assertNotRegex(doc, r'(?i)(?:/(?:Users|home)/|[a-z]:\\Users\\)[\w.-]+')
            self.assertNotRegex(doc, r'[^\x00-\x7f]+\s+\([A-Z][a-z]+ \d+\.\d+\)')

    def test_orche_stays_manual_and_asks_before_mid_run_handoff(self):
        skill = (REPO / 'skills' / 'orche-lite' / 'SKILL.md').read_text(encoding='utf-8')
        self.assertIn('disable-model-invocation: true', skill)
        self.assertIn('ask whether to hand off; if the user agrees, run `handoff-lite` right away', skill)
        self.assertNotIn('ask the user to run `/handoff-lite`', skill)
        self.assertIn('Only the main coordinator runs `handoff-lite` automatically, once', skill)
        self.assertIn('Before the final success reply', skill)
        self.assertIn('verify the exact line `Completed: <run_id>`', skill)
        self.assertNotIn('Never start it without agreement.', skill)
        meta = (REPO / 'skills' / 'orche-lite' / 'agents' / 'openai.yaml').read_text(encoding='utf-8')
        self.assertIn('allow_implicit_invocation: false', meta)
        ref = (REPO / 'skills' / 'orche-lite' / 'reference.md').read_text(encoding='utf-8')
        self.assertIn('[Pre-task briefing](reference.md#pre-task-briefing)', skill)
        self.assertIn('full revised briefing with the same ID and **STOP** again', ref)
        self.assertIn('`--off`', skill.split('### 5. Handoff')[1].split('## ')[0])
        self.assertIn('`--off`', ref.split('## Handoff')[1].split('## ')[0])
        self.assertIn('세션 정리해줘', ref)


class InstallSmokeTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.outside = self.root / 'outside'
        self.outside.mkdir()
        self.home = self.root / 'liteorche-home'
        self.home.mkdir()
        self.artifacts = [
            REPO / 'build',
            REPO / 'dist',
            SCRIPTS / 'build',
            SCRIPTS / 'dist',
        ]
        self.artifact_globs = [
            REPO.glob('*.egg-info'),
            SCRIPTS.glob('*.egg-info'),
        ]
        self.addCleanup(self.cleanup_artifacts)

    def cleanup_artifacts(self):
        for path in self.artifacts:
            if path.exists():
                shutil.rmtree(path, ignore_errors=True)
        for pattern in self.artifact_globs:
            for path in pattern:
                shutil.rmtree(path, ignore_errors=True)

    def make_venv(self, name):
        venv = self.root / name
        subprocess.run([sys.executable, '-m', 'venv', str(venv)],
                       check=True, capture_output=True, text=True)
        python = venv / ('Scripts' if os.name == 'nt' else 'bin') / 'python'
        if os.name == 'nt':
            python = venv / 'Scripts' / 'python.exe'
        self.ensure_build_tools(python)
        return venv, python

    def ensure_build_tools(self, python):
        check = subprocess.run(
            [str(python), '-c',
             'import pip, setuptools; print(pip.__version__, setuptools.__version__)'],
            capture_output=True, text=True)
        if check.returncode == 0:
            pip_ver, st_ver = check.stdout.split()[:2]
            pip_ok = tuple(int(part) for part in pip_ver.split('.')[:2]) >= (21, 3)
            st_ok = tuple(int(part) for part in st_ver.split('.')[:1]) >= (61,)
            if pip_ok and st_ok:
                return
        # Old venv seeds (or Python 3.12+ without setuptools) need the build
        # backend present for --no-build-isolation and PEP 660 editable installs.
        result = subprocess.run(
            [str(python), '-m', 'pip', 'install', '--quiet',
             '--disable-pip-version-check', '--upgrade', 'pip>=21.3',
             'setuptools>=61.0'],
            capture_output=True, text=True)
        self.assertEqual(result.returncode, 0,
                         'failed to prepare build tools:\n' + result.stderr)

    def installed_env(self):
        env = os.environ.copy()
        env.pop('PYTHONPATH', None)
        env.update(LITEORCHE_HOME=str(self.home), HOME=str(self.root), USERPROFILE=str(self.root),
                   PI_CODING_AGENT_DIR='', PATH='', LITEORCHE_DISABLE_EMBEDDED_CLI='1')
        env['PYTHONDONTWRITEBYTECODE'] = '1'
        return env

    def assert_installed_cli(self, venv, python, editable=False):
        env = self.installed_env()
        for name in ('orche', 'liteorche'):
            with self.subTest(name=name):
                script = (venv / 'Scripts' / (name + '.exe') if os.name == 'nt'
                          else venv / 'bin' / name)
                result = subprocess.run([str(script), '--help'], cwd=str(self.outside),
                                        env=env, capture_output=True, text=True)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertIn('doctor', result.stdout)

                result = subprocess.run([str(script), 'doctor'], cwd=str(self.outside),
                                        env=env, capture_output=True, text=True)
                self.assertEqual(result.returncode, 1, result.stderr)
                self.assertIn('Profiles: none', result.stdout)
                self.assertIn('CLI / login status and local hints:', result.stdout)
                self.assertIn(f'{name} init --permissions CHOICE', result.stdout)

        code = (
            'import liteorche\n'
            'print(liteorche.__version__)\n'
            'print(liteorche.__file__)\n'
        )
        result = subprocess.run([str(python), '-c', code], cwd=str(self.outside),
                                env=env, capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        lines = result.stdout.strip().splitlines()
        self.assertEqual(lines[0], '0.4.5')
        module_file = Path(lines[1]).resolve()
        for name in ('orche-lite-wake.ts', 'orche-lite-guard.ts'):
            with self.subTest(extension=name, editable=editable):
                self.assertEqual(module_file.with_name(name).read_bytes(),
                                 (SCRIPTS / 'liteorche' / name).read_bytes())
        if editable:
            self.assertEqual(module_file,
                             (SCRIPTS / 'liteorche' / '__init__.py').resolve())
        else:
            self.assertNotIn(REPO, module_file.parents)

    def test_wheel_build_and_install_outside_repo(self):
        venv, python = self.make_venv('venv-wheel')
        result = subprocess.run(
            [str(python), '-m', 'pip', 'install', '--no-build-isolation',
             '--no-deps', str(REPO)],
            cwd=str(self.outside), capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr + result.stdout)
        self.assert_installed_cli(venv, python, editable=False)
        self.assert_repo_clean()

    def test_editable_install_outside_repo(self):
        venv, python = self.make_venv('venv-editable')
        result = subprocess.run(
            [str(python), '-m', 'pip', 'install', '--no-build-isolation',
             '--no-deps', '-e', str(REPO)],
            cwd=str(self.outside), capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr + result.stdout)
        self.assert_installed_cli(venv, python, editable=True)
        self.assert_repo_clean()

    def assert_repo_clean(self):
        self.cleanup_artifacts()
        for path in self.artifacts:
            self.assertFalse(path.exists(), path)
        for pattern in (REPO.glob('*.egg-info'), SCRIPTS.glob('*.egg-info')):
            self.assertEqual(list(pattern), [])


if __name__ == '__main__':
    unittest.main()
