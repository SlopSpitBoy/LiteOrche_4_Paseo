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
        self.assertEqual(parse_string(project['version']), '0.4.1')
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
        self.assertIn('__version__ = "0.4.1"', init_text)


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
        env['LITEORCHE_HOME'] = str(self.home)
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
                self.assertIn('CLI / authentication hints', result.stdout)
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
        self.assertEqual(lines[0], '0.4.1')
        module_file = Path(lines[1]).resolve()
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
