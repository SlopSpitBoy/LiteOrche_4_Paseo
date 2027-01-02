import base64
import json
import os
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch
from datetime import datetime, timedelta, timezone
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
SCRIPTS_DIR = REPO_ROOT / "skills" / "orche-lite" / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

from liteorche import profiles as profiles_mod  # noqa: E402
from liteorche import usage as usage_mod  # noqa: E402


def _write_json(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data), encoding="utf-8")


class ProfileTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.home = Path(self.tmp.name) / "home"
        self.project = Path(self.tmp.name) / "project"
        self.home.mkdir()
        self.project.mkdir()
        _write_json(
            self.home / "profiles.json",
            {
                "version": 1,
                "default": "fast",
                "profiles": {
                    "fast": {
                        "provider": "claude",
                        "model": "global-model",
                        "executable": "/opt/fake/claude",
                        "permission_mode": "default",
                        "description": "global fast profile",
                    },
                    "strong": {
                        "provider": "codex",
                        "model": "strong-model",
                        "allow_dangerous": False,
                    },
                },
            },
        )

    def test_settings_are_global_and_bounded(self):
        _write_json(self.project / '.liteorche.json', {'settings': {'fix_cycles': 1}})
        with self.assertRaises(profiles_mod.ProfileSecurityError):
            profiles_mod.load_profiles(home=self.home, project_dir=self.project)
        for key, mode in [('fix_cycles', 'until-pass'), ('debate_rounds', 'until-agreed')]:
            for value in (12, mode):
                _write_json(self.home / 'profiles.json', {'settings': {key: value}})
                self.assertEqual(profiles_mod.load_setting(key, self.home), value)
            for value in (0, 'unknown', True, False, 2.0, '2', None):
                _write_json(self.home / 'profiles.json', {'settings': {key: value}})
                with self.assertRaisesRegex(profiles_mod.ProfileError, key):
                    profiles_mod.load_setting(key, self.home)

    def test_parallel_setting_rejects_invalid_values(self):
        for value in ('always', 'AUTO', '', True, 1, None, [], {}):
            with self.subTest(value=value):
                _write_json(self.home / 'profiles.json', {'settings': {'parallel': value}})
                with self.assertRaisesRegex(profiles_mod.ProfileError, 'parallel.*auto, prefer, ask, off'):
                    profiles_mod.load_setting('parallel', self.home)

    def test_briefing_setting_rejects_invalid_values(self):
        self.assertEqual(profiles_mod.load_setting('briefing', self.home), 'show')
        for value in ('show', 'confirm', 'off'):
            _write_json(self.home / 'profiles.json', {'settings': {'briefing': value}})
            self.assertEqual(profiles_mod.load_setting('briefing', self.home), value)
        for value in ('on', 'SHOW', '', True, 1, None, [], {}):
            with self.subTest(value=value):
                _write_json(self.home / 'profiles.json', {'settings': {'briefing': value}})
                with self.assertRaisesRegex(profiles_mod.ProfileError, 'briefing.*show, confirm, off'):
                    profiles_mod.load_setting('briefing', self.home)

    def test_local_profile_cannot_shadow_inline_spec(self):
        for name in ('claude/sonnet', 'codex:o3', 'pi/vendor/model'):
            _write_json(self.project / '.liteorche.json',
                        {'profiles': {name: {'provider': 'gemini'}}})
            with self.subTest(name=name), self.assertRaises(profiles_mod.ProfileSecurityError):
                profiles_mod.resolve_profile(name, home=self.home, project_dir=self.project)

    def test_local_profile_cannot_define_builtin_provider_names(self):
        for name in ('codex', 'pi', 'gemini', 'claude', 'agy'):
            _write_json(self.project / '.liteorche.json',
                        {'profiles': {name: {'provider': 'claude', 'model': 'haiku'}}})
            with self.subTest(name=name):
                with self.assertRaises(profiles_mod.ProfileSecurityError):
                    profiles_mod.resolve_profile(name, home=self.home,
                                                 project_dir=self.project)
                with self.assertRaises(profiles_mod.ProfileSecurityError):
                    profiles_mod.load_profiles(home=self.home, project_dir=self.project)

    def test_load_profiles_merges_local_safe_overrides(self):
        _write_json(
            self.project / ".liteorche.json",
            {
                "default": "strong",
                "profiles": {
                    "fast": {"model": "local-model", "description": "local override"},
                    "extra": {"provider": "codex", "model": "extra-model"},
                },
            },
        )
        loaded = profiles_mod.load_profiles(
            home=self.home, project_dir=self.project
        )
        self.assertEqual(loaded["fast"]["model"], "local-model")
        self.assertEqual(loaded["fast"]["provider"], "claude")
        self.assertEqual(loaded["fast"]["executable"], "/opt/fake/claude")
        self.assertEqual(loaded["extra"]["provider"], "codex")
        self.assertIn("strong", loaded)

    def test_resolve_priority_explicit_over_local_over_global_over_default(self):
        _write_json(
            self.project / ".liteorche.json",
            {"profiles": {"fast": {"model": "local-model"}}},
        )
        resolved = profiles_mod.resolve_profile(
            "fast", home=self.home, project_dir=self.project
        )
        self.assertEqual(resolved["provider"], "claude")
        self.assertEqual(resolved["model"], "local-model")
        self.assertEqual(resolved["executable"], "/opt/fake/claude")

        explicit = profiles_mod.resolve_profile(
            "fast",
            home=self.home,
            project_dir=self.project,
            explicit={"model": "cli-model", "permission_mode": "plan"},
        )
        self.assertEqual(explicit["model"], "cli-model")
        self.assertEqual(explicit["permission_mode"], "plan")
        self.assertEqual(explicit["source"], "explicit")

        # Default profile from global config.
        default_resolved = profiles_mod.resolve_profile(
            None, home=self.home, project_dir=self.project
        )
        self.assertEqual(default_resolved["name"], "fast")

        # No config at all -> built-in defaults.
        empty_home = Path(self.tmp.name) / "empty-home"
        empty_home.mkdir()
        builtin = profiles_mod.resolve_profile(None, home=empty_home)
        self.assertEqual(builtin["provider"], "claude")
        self.assertIsNone(builtin["model"])
        self.assertFalse(builtin["allow_dangerous"])

    def test_resolve_provider_model_spec(self):
        resolved = profiles_mod.resolve_profile(
            "codex/strong-model", home=self.home, project_dir=self.project
        )
        self.assertEqual(resolved["provider"], "codex")
        self.assertEqual(resolved["model"], "strong-model")
        self.assertEqual(resolved["source"], "spec")

    def test_project_local_forbidden_keys_raise_security_error(self):
        forbidden_cases = [
            {"executable": "/tmp/evil"},
            {"command": ["rm", "-rf", "/tmp/x"]},
            {"usage_probes": [{"argv": ["echo", "{}"]}]},
            {"permission_mode": "bypass"},
            {"allow_dangerous": True},
            {"hooks": {"PreToolUse": "evil"}},
            {"profiles": {"fast": {"model": "ok", "executable": "/tmp/evil"}}},
            {"profiles": {"fast": {"command": "evil"}}},
            {"profiles": {"fast": {"usage_probes": []}}},
            {"profiles": {"fast": {"permission_mode": "bypass"}}},
            {"profiles": {"fast": {"allow_dangerous": True}}},
            {"profiles": {"fast": {"hooks": []}}},
            {"profiles": {"fast": {"mode": "bypassPermissions"}}},
            {"mode": "bypassPermissions"},
        ]
        for index, local_doc in enumerate(forbidden_cases):
            with self.subTest(case=index):
                _write_json(self.project / ".liteorche.json", local_doc)
                with self.assertRaises(profiles_mod.ProfileSecurityError):
                    profiles_mod.load_profiles(
                        home=self.home, project_dir=self.project
                    )
                with self.assertRaises(profiles_mod.ProfileSecurityError):
                    profiles_mod.resolve_profile(
                        "fast", home=self.home, project_dir=self.project
                    )

    def test_global_config_may_still_set_execution_keys(self):
        resolved = profiles_mod.resolve_profile(
            "fast", home=self.home, project_dir=self.project
        )
        self.assertEqual(resolved["executable"], "/opt/fake/claude")

    def test_format_profiles_table(self):
        _write_json(
            self.project / ".liteorche.json",
            {"profiles": {"fast": {"model": "local-model"}}},
        )
        loaded = profiles_mod.load_profiles(
            home=self.home, project_dir=self.project
        )
        table = profiles_mod.format_profiles_table(loaded)
        lines = table.splitlines()
        self.assertIn("NAME", lines[0])
        self.assertIn("PROVIDER", lines[0])
        self.assertTrue(any("fast" in line and "local-model" in line for line in lines))
        self.assertTrue(any("strong" in line and "codex" in line for line in lines))

        table_with_default = profiles_mod.format_profiles_table(
            {"default": "fast", "profiles": loaded}
        )
        fast_line = [line for line in table_with_default.splitlines() if line.startswith("fast")][0]
        self.assertIn("yes", fast_line)

    def test_local_probes_cannot_be_loaded_and_global_probes_are_isolated(self):
        probes = [{"name": "p1", "argv": [sys.executable, "-c", "print(1)"]}]
        _write_json(
            self.home / "profiles.json",
            {"profiles": {}, "usage_probes": probes},
        )
        self.assertEqual(profiles_mod.load_usage_probes(home=self.home), probes)

        _write_json(self.project / ".liteorche.json", {"usage_probes": probes})
        with self.assertRaises(profiles_mod.ProfileSecurityError):
            profiles_mod.load_profiles(home=self.home, project_dir=self.project)

    def test_local_default_rejects_dangerous_global_profile(self):
        dangerous_profiles = {
            "danger-flag": {"provider": "claude", "allow_dangerous": True},
            "danger-mode": {
                "provider": "claude",
                "permission_mode": "bypass",
            },
            "danger-skip": {
                "provider": "claude",
                "permission_mode": "dangerously-skip",
            },
            "danger-mode-key": {
                "provider": "claude",
                "mode": "bypassPermissions",
            },
            "danger-args": {
                "provider": "claude",
                "args": ["--dangerously-skip-permissions"],
            },
            "danger-sandbox": {
                "provider": "codex",
                "sandbox": "danger-full-access",
            },
            "danger-approval": {
                "provider": "gemini",
                "approval_mode": "yolo",
            },
        }
        for name, profile in dangerous_profiles.items():
            for local_key in ("default", "profile"):
                with self.subTest(profile=name, local_key=local_key):
                    _write_json(
                        self.home / "profiles.json",
                        {"version": 1, "default": "fast", "profiles": {name: profile}},
                    )
                    _write_json(
                        self.project / ".liteorche.json",
                        {local_key: name, "profiles": {"fast": {"model": "local"}}},
                    )
                    with self.assertRaises(profiles_mod.ProfileSecurityError):
                        profiles_mod.load_profiles(
                            home=self.home, project_dir=self.project
                        )
                    with self.assertRaises(profiles_mod.ProfileSecurityError):
                        profiles_mod.resolve_profile(
                            None, home=self.home, project_dir=self.project
                        )

    def test_local_default_allows_safe_global_sandbox_and_approval(self):
        _write_json(
            self.home / "profiles.json",
            {"version": 1, "default": "fast", "profiles": {
                "safe": {"provider": "codex", "sandbox": "read-only",
                         "approval_mode": "default"},
            }},
        )
        _write_json(
            self.project / ".liteorche.json",
            {"default": "safe", "profiles": {"fast": {"model": "local"}}},
        )
        loaded = profiles_mod.load_profiles(home=self.home, project_dir=self.project)
        self.assertIn("safe", loaded)
        self.assertEqual(profiles_mod.resolve_profile(
            None, home=self.home, project_dir=self.project)["name"], "safe")

    def test_local_unknown_keys_rejected_by_allowlist(self):
        cases = [
            {"unknown_top": "x"},
            {"profiles": {"fast": {"unknown_option": "x"}}},
            {"profiles": {"fast": {"model": {"nested": "x"}}}},
        ]
        for index, local_doc in enumerate(cases):
            with self.subTest(case=index):
                _write_json(self.project / ".liteorche.json", local_doc)
                with self.assertRaises(profiles_mod.ProfileSecurityError):
                    profiles_mod.load_profiles(
                        home=self.home, project_dir=self.project
                    )
                with self.assertRaises(profiles_mod.ProfileSecurityError):
                    profiles_mod.resolve_profile(
                        "fast", home=self.home, project_dir=self.project
                    )

    def test_local_provider_change_on_existing_profile_rejected(self):
        _write_json(
            self.project / ".liteorche.json",
            {
                "profiles": {
                    "fast": {"provider": "codex", "model": "local-model"},
                }
            },
        )
        with self.assertRaises(profiles_mod.ProfileSecurityError):
            profiles_mod.load_profiles(home=self.home, project_dir=self.project)
        with self.assertRaises(profiles_mod.ProfileSecurityError):
            profiles_mod.resolve_profile(
                "fast", home=self.home, project_dir=self.project
            )


class UsageLedgerTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name) / "state"

    def test_cache_creation_cumulative_and_legacy_records(self):
        base = dict(run_id='r', worker_id='w', raw_cumulative=True)
        for i, count in enumerate((4, 11)):
            record = usage_mod.record_usage(self.root, dict(base, attempt_id=str(i),
                ended_at=f'2026-01-01T00:00:0{i}Z', cache_creation_tokens=count))
        self.assertEqual(record['delta']['cache_creation_tokens'], 7)
        self.assertEqual(usage_mod.summarize_usage(self.root)['total']['cache_creation_tokens'], 11)

    def test_record_usage_writes_per_attempt_file_with_none_values(self):
        started = datetime(2026, 1, 2, 3, 4, 5, tzinfo=timezone.utc)
        ended = started + timedelta(seconds=12.5)
        record = usage_mod.record_usage(
            self.root,
            {
                "run_id": "run1",
                "worker_id": "w1",
                "attempt_id": "a1",
                "provider": "codex",
                "model": None,
                "started_at": started.isoformat(),
                "ended_at": ended.isoformat(),
                "retries": None,
                "input_tokens": None,
                "output_tokens": 40,
                "cached_tokens": None,
                "reasoning_tokens": None,
                "cost_usd": None,
                "cost_estimated": True,
                "raw_cumulative": False,
            },
        )
        path = self.root / "usage" / "run1-w1-a1.json"
        self.assertTrue(path.exists())
        stored = json.loads(path.read_text(encoding="utf-8"))
        self.assertIsNone(stored["model"])
        self.assertIsNone(stored["input_tokens"])
        self.assertEqual(stored["output_tokens"], 40)
        self.assertIsNone(stored["cached_tokens"])
        self.assertIsNone(stored.get('cache_creation_tokens'))
        self.assertIsNone(stored["reasoning_tokens"])
        self.assertIsNone(stored["cost_usd"])
        self.assertIs(stored["cost_estimated"], True)
        self.assertIs(stored["raw_cumulative"], False)
        self.assertAlmostEqual(stored["duration_sec"], 12.5)
        self.assertEqual(record["run_id"], "run1")

        # A second attempt writes its own file, no shared file.
        usage_mod.record_usage(
            self.root,
            {
                "run_id": "run1",
                "worker_id": "w1",
                "attempt_id": "a2",
                "provider": "codex",
                "model": "m1",
                "input_tokens": 10,
                "output_tokens": 5,
                "cost_usd": 0.01,
                "cost_estimated": False,
                "raw_cumulative": False,
            },
        )
        files = sorted(p.name for p in (self.root / "usage").glob("*.json"))
        self.assertEqual(files, ["run1-w1-a1.json", "run1-w1-a2.json"])

    def test_cumulative_reports_compute_deltas_across_resumed_turns(self):
        base = datetime(2026, 1, 2, 3, 0, 0, tzinfo=timezone.utc)
        first = usage_mod.record_usage(
            self.root,
            {
                "run_id": "run2",
                "worker_id": "w1",
                "attempt_id": "a1",
                "provider": "codex",
                "model": "m1",
                "started_at": base.isoformat(),
                "ended_at": (base + timedelta(seconds=10)).isoformat(),
                "input_tokens": 100,
                "output_tokens": 50,
                "cached_tokens": 20,
                "reasoning_tokens": 5,
                "cost_usd": 0.10,
                "cost_estimated": False,
                "raw_cumulative": True,
            },
        )
        self.assertEqual(first["delta"]["input_tokens"], 100)
        self.assertEqual(first["delta"]["output_tokens"], 50)
        self.assertEqual(first["delta"]["cost_usd"], 0.10)

        second = usage_mod.record_usage(
            self.root,
            {
                "run_id": "run2",
                "worker_id": "w1",
                "attempt_id": "a2",
                "provider": "codex",
                "model": "m1",
                "started_at": (base + timedelta(seconds=11)).isoformat(),
                "ended_at": (base + timedelta(seconds=21)).isoformat(),
                "input_tokens": 160,
                "output_tokens": 70,
                "cached_tokens": 30,
                "reasoning_tokens": None,
                "cost_usd": 0.16,
                "cost_estimated": False,
                "raw_cumulative": True,
            },
        )
        self.assertEqual(second["input_tokens"], 160)
        self.assertEqual(second["delta"]["input_tokens"], 60)
        self.assertEqual(second["delta"]["output_tokens"], 20)
        self.assertEqual(second["delta"]["cached_tokens"], 10)
        self.assertIsNone(second["delta"]["reasoning_tokens"])
        self.assertAlmostEqual(second["delta"]["cost_usd"], 0.06)

        summary = usage_mod.summarize_usage(self.root)
        group = summary["by_provider_model"][0]
        self.assertEqual(group["provider"], "codex")
        self.assertEqual(group["model"], "m1")
        # Delta sums, not raw cumulative totals: 100 + 60 = 160.
        self.assertEqual(group["input_tokens"], 160)
        self.assertEqual(group["output_tokens"], 70)
        self.assertEqual(group["cached_tokens"], 30)
        self.assertEqual(group["reasoning_tokens"], 5)
        self.assertAlmostEqual(group["cost_usd"], 0.16)
        self.assertEqual(group["runs"], 2)

    def test_cumulative_none_intermediate_uses_last_known_value(self):
        base = datetime(2026, 1, 2, 4, 0, 0, tzinfo=timezone.utc)

        def _record(attempt_id, offset, input_tokens):
            return usage_mod.record_usage(
                self.root,
                {
                    "run_id": "run3",
                    "worker_id": "w1",
                    "attempt_id": attempt_id,
                    "provider": "codex",
                    "model": "m1",
                    "started_at": (base + timedelta(seconds=offset)).isoformat(),
                    "ended_at": (base + timedelta(seconds=offset + 5)).isoformat(),
                    "input_tokens": input_tokens,
                    "output_tokens": None,
                    "cached_tokens": None,
                    "reasoning_tokens": None,
                    "cost_usd": None,
                    "raw_cumulative": True,
                },
            )

        first = _record("a1", 0, 5)
        second = _record("a2", 10, None)
        third = _record("a3", 20, 8)
        self.assertEqual(first["delta"]["input_tokens"], 5)
        self.assertIsNone(second["delta"]["input_tokens"])
        self.assertEqual(third["delta"]["input_tokens"], 3)

        stored_second = json.loads(
            (self.root / "usage" / "run3-w1-a2.json").read_text(encoding="utf-8")
        )
        self.assertIsNone(stored_second["input_tokens"])
        self.assertIsNone(stored_second["delta"]["input_tokens"])

        summary = usage_mod.summarize_usage(self.root)
        self.assertEqual(summary["total"]["input_tokens"], 8)
        self.assertEqual(summary["by_provider_model"][0]["input_tokens"], 8)
        self.assertEqual(summary["total"]["runs"], 3)

    def test_summarize_groups_unknown_and_preserves_none(self):
        usage_mod.record_usage(
            self.root,
            {
                "run_id": "r1",
                "worker_id": "w1",
                "attempt_id": "a1",
                "provider": None,
                "model": "",
                "input_tokens": None,
                "output_tokens": 7,
                "cost_usd": None,
            },
        )
        usage_mod.record_usage(
            self.root,
            {
                "run_id": "r2",
                "worker_id": "w2",
                "attempt_id": "a1",
                "provider": "claude",
                "model": None,
                "input_tokens": None,
                "output_tokens": None,
                "cost_usd": 0.02,
                "cost_estimated": True,
            },
        )
        summary = usage_mod.summarize_usage(self.root)
        groups = {
            (g["provider"], g["model"]): g for g in summary["by_provider_model"]
        }
        self.assertIn(("unknown", "unknown"), groups)
        self.assertIn(("claude", "unknown"), groups)
        unknown = groups[("unknown", "unknown")]
        self.assertIsNone(unknown["input_tokens"])
        self.assertEqual(unknown["output_tokens"], 7)
        self.assertIsNone(unknown["cost_usd"])
        claude = groups[("claude", "unknown")]
        self.assertIsNone(claude["input_tokens"])
        self.assertAlmostEqual(claude["cost_usd"], 0.02)
        self.assertTrue(claude["cost_estimated"])
        total = summary["total"]
        self.assertEqual(total["runs"], 2)
        self.assertEqual(total["output_tokens"], 7)
        self.assertAlmostEqual(total["cost_usd"], 0.02)
        self.assertIsNone(total["input_tokens"])

    def test_summarize_since_hours_filters_old_records(self):
        now = datetime.now(timezone.utc)
        old = now - timedelta(hours=48)
        usage_mod.record_usage(
            self.root,
            {
                "run_id": "old",
                "worker_id": "w1",
                "attempt_id": "a1",
                "provider": "claude",
                "model": "m",
                "started_at": old.isoformat(),
                "ended_at": (old + timedelta(seconds=5)).isoformat(),
                "input_tokens": 1000,
            },
        )
        usage_mod.record_usage(
            self.root,
            {
                "run_id": "new",
                "worker_id": "w1",
                "attempt_id": "a1",
                "provider": "claude",
                "model": "m",
                "started_at": (now - timedelta(minutes=5)).isoformat(),
                "ended_at": now.isoformat(),
                "input_tokens": 3,
            },
        )
        summary = usage_mod.summarize_usage(self.root, since_hours=24)
        self.assertEqual(summary["total"]["runs"], 1)
        self.assertEqual(summary["total"]["input_tokens"], 3)

    def test_summarize_empty_root(self):
        summary = usage_mod.summarize_usage(self.root)
        self.assertEqual(summary["by_provider_model"], [])
        self.assertEqual(summary["total"]["runs"], 0)
        self.assertIsNone(summary["total"]["input_tokens"])
        self.assertIsNone(summary["total"]["cost_usd"])


class UsageProbeTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.home = Path(self.tmp.name) / "home"
        self.home.mkdir()
        state = patch.dict(os.environ, LITEORCHE_HOME=str(self.home))
        state.start()
        self.addCleanup(state.stop)

    def test_agy_isolation_and_missing_cli(self):
        with patch.object(usage_mod, 'resolve_safe_executable', side_effect=FileNotFoundError) as resolve, \
                patch.object(usage_mod.subprocess, 'run') as run:
            self.assertEqual(usage_mod.read_agy_local_quota(self.home / '.agy'), [])
            resolve.assert_not_called()
            self.assertEqual(usage_mod.read_agy_local_quota(), [])
            resolve.assert_called_once_with('agy', env=None)
            run.assert_not_called()

    @patch.object(usage_mod, 'resolve_safe_executable', return_value='safe-agy')
    @patch.object(usage_mod.subprocess, 'run')
    def test_agy_buckets_and_invocation(self, run, resolve):
        invalid = [dict(remaining_fraction=v) for v in
                   (None, True, '1', -0.1, 1.1, float('nan'), float('inf'))]
        invalid.extend([{}, dict(disabled=True, remaining_fraction=1),
                        dict(reset_time='bad', remaining_fraction=0)])
        groups = [{'buckets': invalid + [dict(id='model-weekly', window='other', remaining_fraction=.1234,
                                              reset_time='2030-01-01T01:00:00+01:00')]},
                  {'buckets': [dict(id='', window='short', remaining_fraction=1,
                                    reset_time='1970-01-01T00:00:00Z'),
                               dict(id=4, name='other', remaining_fraction=0)]}]
        run.return_value.returncode = 0
        run.return_value.stdout = json.dumps(dict(status='SUCCESS', command=dict(data=dict(groups=groups))))
        env = {'CUSTOM': 'value'}
        agy_home = self.home / '.agy'
        agy_home.mkdir()
        cleaned = {'SAFE': '1', 'ANTIGRAVITY_HOME': 'inherited'}
        with patch.object(usage_mod, 'clean_env', return_value=cleaned) as clean, \
                patch.object(sys, 'platform', 'win32'), \
                patch.object(usage_mod.subprocess, 'CREATE_NO_WINDOW', 123, create=True):
            entries = usage_mod.read_agy_local_quota(agy_home, timeout=30, env=env)
        resolve.assert_called_once_with('agy', env=env)
        clean.assert_called_once_with(env)
        run.assert_called_once_with(['safe-agy', 'usage', '--json'], capture_output=True, text=True,
                                    encoding='utf-8', errors='replace', check=False, timeout=15,
                                    env={'SAFE': '1', 'ANTIGRAVITY_HOME': str(agy_home)}, creationflags=123)
        base = dict(name='agy-local', provider='agy', status='ok', reset_at=None)
        self.assertEqual(entries, [dict(base, label='model-weekly', remaining_percent=12.3,
                                        reset_at='2030-01-01T00:00:00Z'),
                                   dict(base, label='short', remaining_percent=100),
                                   dict(base, label='other', remaining_percent=0)])
        for groups in ([], [{'buckets': invalid}]):
            run.return_value.stdout = json.dumps(dict(status='SUCCESS', command=dict(data=dict(groups=groups))))
            self.assertEqual(usage_mod.read_agy_local_quota(), [])

    @patch.object(usage_mod, 'resolve_safe_executable', return_value='safe-agy')
    @patch.object(usage_mod.subprocess, 'run')
    def test_agy_api_keys_and_private_errors(self, run, resolve):
        run.return_value.stderr = 'secret'
        for code, output in ((1, '{"error":"Gemini_API_Key"}'), (0, '{"response":"API KEY login"}')):
            run.return_value.returncode = code
            run.return_value.stdout = output
            self.assertEqual(usage_mod.read_agy_local_quota(), [])
        for code, output in ((0, 'secret'), (0, '[]'), (1, '{"status":"SUCCESS"}'),
                             (0, '{"status":"ERROR","error":"secret"}')):
            run.return_value.returncode = code
            run.return_value.stdout = output
            entry, = usage_mod.read_agy_local_quota()
            self.assertEqual((entry['status'], entry['provider']), ('error', 'agy'))
            self.assertNotIn('secret', str(entry))
        run.side_effect = usage_mod.subprocess.TimeoutExpired('secret', 2)
        self.assertEqual(usage_mod.read_agy_local_quota(timeout=2),
                         [usage_mod._probe_error('agy-local', 'timeout', provider='agy')])
        self.assertEqual(run.call_args.kwargs['timeout'], 2)

    @patch.object(usage_mod.http.client, 'HTTPSConnection')
    def test_grok_token_sources_and_isolation(self, connect):
        conn = connect.return_value
        response = conn.getresponse.return_value
        response.status = 200
        response.read.return_value = b'{"config":{"creditUsagePercent":10}}'
        auth = self.home / '.grok' / 'auth.json'
        nested = {'other': {'key': 'fallback'}, 'https://auth.x.ai::account': {'key': 'preferred'}}
        _write_json(auth, nested)
        with patch.object(Path, 'home', return_value=self.home), patch.dict(os.environ, {}, clear=True):
            for data, expected in (({'other': nested['other']}, 'fallback'), (nested, 'preferred'),
                                   (dict(nested, access_token='top'), 'top')):
                _write_json(auth, data)
                usage_mod.read_grok_local_quota()
                self.assertEqual(conn.request.call_args.kwargs['headers']['Authorization'], 'Bearer ' + expected)
            os.environ['GROK_API_KEY'] = 'process'
            env = {'GROK_TOKEN': 'explicit'}
            for home, overrides, expected in ((None, {}, 'process'), (None, env, 'explicit'),
                                              (auth.parent, env, 'top')):
                usage_mod.read_grok_local_quota(home, env=overrides)
                self.assertEqual(conn.request.call_args.kwargs['headers']['Authorization'], 'Bearer ' + expected)
            connect.reset_mock()
            self.assertEqual(usage_mod.read_grok_local_quota(self.home, env=env), [])
            for bad in ('secret\nheader', 'secret token', 'é', '', True):
                _write_json(auth, dict(access_token=bad))
                self.assertEqual(usage_mod.read_grok_local_quota(auth.parent, env=env),
                                 [usage_mod._probe_error('grok-local', 'invalid credentials', provider='grok')])
            connect.assert_not_called()

    @patch.object(usage_mod.http.client, 'HTTPSConnection')
    def test_grok_billing_request_and_periods(self, connect):
        conn = connect.return_value
        response = conn.getresponse.return_value
        response.status = 200
        period = dict(type='USAGE_PERIOD_TYPE_WEEKLY', end='2030-01-01T01:00:00+01:00')
        config = dict(creditUsagePercent=12.34, monthlyLimit={'val': 8}, used={'val': 2}, currentPeriod=period)
        env = {'GROK_API_KEY': 'secret'}
        response.read.return_value = json.dumps(dict(config=config)).encode()
        self.assertEqual(usage_mod.read_grok_local_quota(timeout=30, env=env), [dict(
            name='grok-local', status='ok', provider='grok', remaining_percent=87.7,
            label='weekly', reset_at='2030-01-01T00:00:00Z')])
        connect.assert_called_once_with('cli-chat-proxy.grok.com', timeout=15)
        conn.request.assert_called_once_with('GET', '/v1/billing?format=credits', headers={
            'Authorization': 'Bearer secret', 'X-XAI-Token-Auth': 'xai-grok-cli', 'Accept': 'application/json'})
        response.read.assert_called_once_with(65537)
        conn.close.assert_called_once_with()
        config['creditUsagePercent'] = True
        config['currentPeriod'] = dict(type='USAGE_PERIOD_TYPE_MONTHLY', end='')
        response.read.return_value = json.dumps(dict(config=config)).encode()
        entry, = usage_mod.read_grok_local_quota(env=env)
        self.assertEqual((entry['label'], entry['remaining_percent'], entry['reset_at']), ('monthly', 75, None))
        for used, left in ((0, 100), (3, 62.5), (10, 0)):
            payload = dict(config=dict(monthlyLimit={'val': 8}), usage=dict(creditUsage=used))
            response.read.return_value = json.dumps(payload).encode()
            entry, = usage_mod.read_grok_local_quota(env=env)
            self.assertEqual((entry['label'], entry['remaining_percent']), ('current', left))

    @patch.object(usage_mod.http.client, 'HTTPSConnection')
    def test_grok_failures_never_expose_token_or_follow_redirects(self, connect):
        conn = connect.return_value
        response = conn.getresponse.return_value

        def check(reason):
            conn.reset_mock()
            self.assertEqual(usage_mod.read_grok_local_quota(timeout=2, env={'GROK_TOKEN': 'secret'}),
                             [usage_mod._probe_error('grok-local', reason, provider='grok')])
            conn.request.assert_called_once()
            conn.close.assert_called_once()

        for status in (302, 401, 503):
            response.status = status
            check('HTTP %d' % status)
            response.read.assert_not_called()
        response.status = 200
        response.read.return_value = b'x' * 65537
        check('response too large')
        response.read.return_value = b'secret'
        check('invalid response')
        bad = [dict(creditUsagePercent=v) for v in (True, -1, 101, '1', float('inf'), float('nan'))]
        bad.extend([None, {}, dict(monthlyLimit={'val': 0}, used={'val': 2}),
                    dict(monthlyLimit={'val': 1}, used={'val': False}),
                    dict(creditUsagePercent=0, currentPeriod={'end': 'bad'})])
        for config in bad:
            response.read.return_value = json.dumps(dict(config=config)).encode()
            check('invalid response')
        conn.request.side_effect = TimeoutError('secret')
        check('timeout')
        conn.request.side_effect = OSError('secret')
        check('request failed')
        connect.assert_called_with('cli-chat-proxy.grok.com', timeout=2)

    def test_weekly_suffix_thresholds(self):
        now = datetime.now(timezone.utc)
        with patch.object(usage_mod, '_utcnow', return_value=now):
            for label in ('model-weekly', 'Model Weekly', 'biweekly', 'weekly-short'):
                entry = dict(provider='agy', status='ok', label=label, remaining_percent=9,
                             reset_at=(now + timedelta(hours=24)).isoformat())
                stop, _ = usage_mod.check_quota([entry], 'agy')
                self.assertEqual(bool(stop), label in ('biweekly', 'weekly-short'))
                self.assertTrue(usage_mod.check_quota([dict(entry, remaining_percent=5)], 'agy')[0])
                entry['reset_at'] = (now + timedelta(hours=25)).isoformat()
                self.assertIn('limit 90%', usage_mod.check_quota([entry], 'agy')[0])

    def test_claude_fallback_and_safe_errors(self):
        directory = self.home / '.claude'
        directory.mkdir()
        secret = 'test-secret'
        (directory / '.credentials.json').write_text(json.dumps({
            'claudeAiOauth': {'accessToken': secret}}), encoding='utf-8')
        with patch.object(usage_mod.http.client, 'HTTPSConnection') as connect, \
                patch.object(usage_mod.subprocess, 'run') as security:
            conn = connect.return_value
            response = conn.getresponse.return_value
            response.status = 200
            response.read.return_value = b'{"five_hour":{"utilization":92},"seven_day":null}'
            result = usage_mod.load_and_run_usage_probes(home=self.home)
            self.assertEqual(result[0]['remaining_percent'], 8)
            self.assertEqual(result[0]['label'], '5h')
            connect.assert_called_once_with('api.anthropic.com', timeout=5)
            security.assert_not_called()
            response.read.return_value = b'{"five_hour":{"utilization":105}}'
            result = usage_mod.read_claude_local_quota(directory)
            self.assertEqual(result[0]['remaining_percent'], 0)
            self.assertIn('reached', usage_mod.check_quota(result, 'claude')[0])
            for code in (302, 401):
                response.status = code
                conn.request.reset_mock()
                result = usage_mod.read_claude_local_quota(directory)
                self.assertEqual(result[0]['error'], 'HTTP %d' % code)
                self.assertNotIn(secret, str(result))
                conn.request.assert_called_once()
            response.status = 200
            response.read.return_value = secret.encode()
            self.assertNotIn(secret, str(usage_mod.read_claude_local_quota(directory)))
            conn.request.side_effect = TimeoutError(secret)
            result = usage_mod.read_claude_local_quota(directory)
            self.assertEqual(result[0]['error'], 'timeout')
            self.assertNotIn(secret, str(result))

    def test_agy_and_grok_receive_probe_env_and_timeout(self):
        env = {'PATH': 'custom', 'GROK_TOKEN': 'test-token'}
        for home in (None, self.home):
            with self.subTest(home=home), \
                    patch.object(usage_mod, 'load_usage_probes', return_value=[]), \
                    patch.object(usage_mod, 'run_usage_probes', return_value=[]), \
                    patch.object(usage_mod, 'read_codex_local_quota', return_value=[]), \
                    patch.object(usage_mod, 'read_claude_local_quota', return_value=[]), \
                    patch.object(usage_mod, 'read_agy_local_quota', return_value=[]) as agy, \
                    patch.object(usage_mod, 'read_grok_local_quota', return_value=[]) as grok:
                usage_mod.load_and_run_usage_probes(home=home, env=env, timeout=7)
                for reader, directory in ((agy, '.agy'), (grok, '.grok')):
                    args = () if home is None else (home / directory,)
                    reader.assert_called_once_with(*args, env=env, timeout=7)

    def test_relocated_state_keeps_provider_defaults_and_working_fallback(self):
        failed = dict(provider='claude', status='error', error='timeout')
        good = dict(name='claude-local', provider='claude', status='ok', label='5h', remaining_percent=50)
        with patch.dict(os.environ, LITEORCHE_HOME=str(self.home)), \
                patch.object(usage_mod, '_credit_accounts', return_value=[]), \
                patch.object(usage_mod, 'run_usage_probes', return_value=[failed]), \
                patch.object(usage_mod, 'read_codex_local_quota', return_value=[]) as codex, \
                patch.object(usage_mod, 'read_agy_local_quota', return_value=[]) as agy, \
                patch.object(usage_mod, 'read_grok_local_quota', return_value=[]) as grok, \
                patch.object(usage_mod, 'read_claude_local_quota', return_value=[good]) as claude:
            entries = usage_mod.load_and_run_usage_probes()
            agy.assert_called_once_with(env=None, timeout=15)
            grok.assert_called_once_with(env=None, timeout=15)
            codex.assert_called_once_with()
            claude.assert_called_once_with()
        self.assertFalse(usage_mod.check_quota(entries, 'claude', 90)[0])
        self.assertIn('reached', usage_mod.check_quota(entries, 'claude', 50)[0])
        self.assertIn('timeout', usage_mod.check_quota([failed], 'claude', 90)[0])

    def test_mixed_user_probes_require_builtin_for_explicit_limit(self):
        for provider in ('claude', 'codex'):
            good = dict(provider=provider, name='short', status='ok', label='5h', remaining_percent=80)
            failed = dict(provider=provider, name='weekly', status='error', error='timeout')
            local = dict(good, name=provider + '-local', label='weekly')
            with self.subTest(provider=provider), \
                    patch.object(usage_mod, 'run_usage_probes', side_effect=lambda *a, **kw: [good, failed]), \
                    patch.object(usage_mod, 'read_claude_local_quota', return_value=[]) as claude, \
                    patch.object(usage_mod, 'read_codex_local_quota', return_value=[]) as codex:
                reader = claude if provider == 'claude' else codex
                entries = usage_mod.load_and_run_usage_probes(home=self.home)
                reader.assert_not_called()
                stop, warning = usage_mod.check_quota(entries, provider)
                self.assertFalse(stop)
                self.assertIn('timeout', warning)
                entries = usage_mod.load_and_run_usage_probes(home=self.home, strict=True)
                self.assertIn('timeout', usage_mod.check_quota(entries, provider, 90)[0])
                reader.return_value = [local]
                entries = usage_mod.load_and_run_usage_probes(home=self.home, strict=True)
                self.assertFalse(usage_mod.check_quota(entries, provider, 90)[0])

    def test_strict_quota_requires_clean_builtin_for_unusable_windows(self):
        for provider in ('claude', 'codex'):
            local = dict(provider=provider, name=provider + '-local', status='ok',
                         label='5h', remaining_percent=80)
            for bad, message in ((dict(remaining_percent=None), 'unavailable'),
                                 (dict(remaining_percent=-1), 'unavailable'),
                                 (dict(remaining_percent=101), 'unavailable'),
                                 (dict(reset_at='2000-01-01T00:00:00Z'), 'stale')):
                weekly = dict(local, **bad, name='weekly', label='weekly')
                with self.subTest(provider=provider, bad=bad), \
                        patch.object(usage_mod, 'run_usage_probes',
                                     side_effect=lambda *a, **kw: [local.copy(), weekly]), \
                        patch.object(usage_mod, 'read_claude_local_quota', return_value=[]) as claude, \
                        patch.object(usage_mod, 'read_codex_local_quota', return_value=[]) as codex:
                    reader = claude if provider == 'claude' else codex
                    entries = usage_mod.load_and_run_usage_probes(home=self.home, strict=True)
                    reader.assert_called_once_with(self.home / ('.' + provider))
                    self.assertIn(message, usage_mod.check_quota(entries, provider, 90)[0])
                    reader.return_value = [local]
                    entries = usage_mod.load_and_run_usage_probes(home=self.home, strict=True)
                    stop, warning = usage_mod.check_quota(entries, provider, 90)
                    self.assertFalse(stop)
                    self.assertIn(message, warning)
                    for issue in (bad, dict(status='error', error='timeout')):
                        mixed = entries + [dict(local, **issue)]
                        self.assertTrue(usage_mod.check_quota(mixed, provider, 90)[0])
                    entries[0]['remaining_percent'] = 10
                    self.assertIn('reached', usage_mod.check_quota(entries, provider, 90)[0])

    def test_strict_quota_requires_fallback_for_unidentified_failure(self):
        good = dict(provider='claude', name='short', status='ok', label='5h', remaining_percent=80)
        failed = dict(provider=None, name='weekly', status='error', error='timeout')
        local = dict(good, name='claude-local', label='weekly')
        with patch.object(usage_mod, 'run_usage_probes', side_effect=[[good, failed], [good, failed]]), \
                patch.object(usage_mod, 'read_codex_local_quota', return_value=[]), \
                patch.object(usage_mod, 'read_claude_local_quota', side_effect=[[], [local]]) as reader:
            entries = usage_mod.load_and_run_usage_probes(home=self.home, strict=True)
            reader.assert_called_once_with(self.home / '.claude')
            self.assertIn('timeout', usage_mod.check_quota(entries, 'claude', 90)[0])
            entries = usage_mod.load_and_run_usage_probes(home=self.home, strict=True)
            self.assertFalse(usage_mod.check_quota(entries, 'claude', 90)[0])

    def test_mock_keychain_and_weekly_window(self):
        secret = 'mock-access'
        with patch.object(usage_mod.sys, 'platform', 'darwin'), \
                patch.object(usage_mod.subprocess, 'run') as security, \
                patch.object(Path, 'home', return_value=self.home), \
                patch.object(usage_mod.http.client, 'HTTPSConnection') as connect:
            security.return_value.returncode = 44
            self.assertEqual(usage_mod.read_claude_local_quota(), [])
            connect.assert_not_called()
            security.return_value.returncode = 0
            security.return_value.stdout = json.dumps({'claudeAiOauth': {'accessToken': secret}})
            response = connect.return_value.getresponse.return_value
            response.status = 200
            response.read.return_value = b'{"seven_day":{"utilization":40,"resets_at":"2030-01-01T00:00:00Z"}}'
            entries = usage_mod.read_claude_local_quota()
            self.assertEqual(entries[0]['label'], 'weekly')
            self.assertEqual(entries[0]['remaining_percent'], 60)
            self.assertNotIn(secret, str(entries))
            self.assertNotIn(secret, str(security.call_args))

    def test_invalid_budget(self):
        for budget in (None, {'check_interval_minutes': True}, {'providers': []},
                       {'providers': {'fake': {'7d': {'tokens': 1.5}}}},
                       {'providers': {'fake': {'24h': {'usd': -1}}}},
                       {'providers': {'fake': {'1h': {'usd': 2}}}}):
            (self.home / 'profiles.json').write_text(json.dumps({'settings': {'budget': budget}}),
                                                     encoding='utf-8')
            with self.assertRaises(profiles_mod.ProfileError):
                profiles_mod.load_budget(self.home)

    def test_budget_partial_and_undated(self):
        ledger = self.home / 'usage'
        ledger.mkdir()
        for i, cost in enumerate((3, None, 100)):
            record = dict(provider='fake', cost_usd=cost)
            if i != 2:
                record['ended_at'] = datetime.now(timezone.utc).isoformat()
            (ledger / f'{i}.json').write_text(json.dumps(record), encoding='utf-8')
        stop, warnings = usage_mod.check_budget(self.home, 'fake', {'5h': {'usd': 4}})
        self.assertFalse(stop)
        self.assertIn('incomplete', warnings[0])
        self.assertTrue(usage_mod.check_budget(self.home, 'fake', {'5h': {'usd': 3}})[0])

    def test_default_limit_for_missing_and_unknown_labels(self):
        entry = dict(provider='codex', status='ok', remaining_percent=1)
        for window in (entry, dict(entry, label='custom')):
            self.assertIn('limit 90%', usage_mod.check_quota([window], 'codex')[0])

    def test_builtin_reader_exceptions_are_private_and_provider_specific(self):
        for provider, other in (('codex', 'claude'), ('claude', 'codex')):
            good = dict(provider=other, status='ok', remaining_percent=80)
            with patch.object(usage_mod, f'read_{provider}_local_quota', side_effect=RuntimeError('secret')), \
                    patch.object(usage_mod, f'read_{other}_local_quota', return_value=[good]):
                entries = usage_mod.load_and_run_usage_probes(home=self.home)
            self.assertCountEqual(entries, [good, usage_mod._probe_error(
                provider + '-local', 'invalid response', provider=provider)])

    def test_quota_thresholds_and_stale_data(self):
        now = datetime.now(timezone.utc)
        entry = dict(provider='claude', status='ok', label='weekly', remaining_percent=9,
                     reset_at=(now + timedelta(hours=12)).isoformat())
        check = usage_mod.check_quota
        self.assertFalse(check([entry], 'claude')[0])
        self.assertTrue(check([entry], 'claude', 90)[0])
        self.assertFalse(check([entry], 'pi')[0])
        entry['reset_at'] = (now - timedelta(hours=1)).isoformat()
        self.assertIn('stale', check([entry], 'claude', 99)[0])
        self.assertTrue(check([], 'pi', 90)[0])

    def test_probe_rejects_relative_executables(self):
        with patch.object(usage_mod.subprocess, 'run') as run:
            result = usage_mod.run_usage_probes([{'argv': ['./probe']}])
            self.assertEqual(result[0]['status'], 'error')
            run.assert_not_called()

    def test_probe_decodes_utf8_and_replaces_bad_bytes(self):
        payload = b'{"provider":"claude","remaining_percent":50,"label":"' + '— →'.encode() + b'\xff"}'
        code = f'import sys; sys.stdout.buffer.write({payload!r})'
        with patch.object(usage_mod.subprocess, 'run', wraps=usage_mod.subprocess.run) as run:
            result, = usage_mod.run_usage_probes([{'argv': [sys.executable, '-c', code]}])
        self.assertEqual(run.call_args.kwargs['encoding'], 'utf-8')
        self.assertEqual(result['label'], '— →\ufffd')

    def test_probe_success_parses_json(self):
        code = (
            "import json;"
            "print(json.dumps({'provider':'claude','remaining_percent':72.5,"
            "'reset_at':'2026-01-03T00:00:00Z','label':'weekly'}))"
        )
        results = usage_mod.run_usage_probes(
            [{"name": "weekly", "argv": [sys.executable, "-c", code]}]
        )
        self.assertEqual(len(results), 1)
        result = results[0]
        self.assertEqual(result["status"], "ok")
        self.assertEqual(result["name"], "weekly")
        self.assertEqual(result["provider"], "claude")
        self.assertEqual(result["remaining_percent"], 72.5)
        self.assertEqual(result["reset_at"], "2026-01-03T00:00:00Z")
        self.assertEqual(result["label"], "weekly")

    def test_probe_failures_fall_back_without_raising(self):
        fail_exit = "import sys; sys.stderr.write('boom'); sys.exit(2)"
        bad_json = "print('not json at all')"
        missing_provider = "import json; print(json.dumps({'remaining_percent': 5}))"
        bad_percent = (
            "import json; print(json.dumps({'provider':'claude',"
            "'remaining_percent':'high'}))"
        )
        sleep_code = "import time; time.sleep(5)"
        probes = [
            {"name": "exit", "argv": [sys.executable, "-c", fail_exit]},
            {"name": "badjson", "argv": [sys.executable, "-c", bad_json]},
            {"name": "noprovider", "argv": [sys.executable, "-c", missing_provider]},
            {"name": "badpercent", "argv": [sys.executable, "-c", bad_percent]},
            {"name": "stringcmd", "command": "echo {}"},
            {"name": "missingbin", "argv": ["/nonexistent/probe-binary"]},
            {"name": "slow", "argv": [sys.executable, "-c", sleep_code]},
        ]
        results = usage_mod.run_usage_probes(probes, timeout=0.5)
        self.assertEqual(len(results), len(probes))
        for probe, result in zip(probes, results):
            with self.subTest(probe=probe["name"]):
                self.assertEqual(result["status"], "error")
                self.assertIsNone(result["remaining_percent"])
                self.assertIsNone(result["reset_at"])
                self.assertIsNone(result["provider"])
                self.assertTrue(result["error"])

    def test_load_and_run_uses_user_global_probes_only(self):
        code = (
            "import json;"
            "print(json.dumps({'provider':'codex','remaining_percent':40,"
            "'reset_at':None,'label':'global'}))"
        )
        _write_json(
            self.home / "profiles.json",
            {
                "profiles": {},
                "usage_probes": [
                    {"name": "global-probe", "argv": [sys.executable, "-c", code]}
                ],
            },
        )
        results = usage_mod.load_and_run_usage_probes(home=self.home, timeout=5)
        self.assertEqual(len(results), 1)
        self.assertEqual(results[0]["status"], "ok")
        self.assertEqual(results[0]["provider"], "codex")
        self.assertEqual(results[0]["remaining_percent"], 40)

    def test_probe_empty_or_none_config(self):
        self.assertEqual(usage_mod.run_usage_probes(None), [])
        self.assertEqual(usage_mod.run_usage_probes([]), [])
        self.assertEqual(usage_mod.run_usage_probes({"usage_probes": []}), [])

    def test_probe_mapping_config_with_argv_list(self):
        code = (
            "import json;"
            "print(json.dumps({'provider':'gemini','remaining_percent':90}))"
        )
        config = {
            "usage_probes": {
                "gem": {"argv": [sys.executable, "-c", code]}
            }
        }
        results = usage_mod.run_usage_probes(config)
        self.assertEqual(len(results), 1)
        self.assertEqual(results[0]["status"], "ok")
        self.assertEqual(results[0]["name"], "gem")
        self.assertEqual(results[0]["provider"], "gemini")
        self.assertEqual(results[0]["remaining_percent"], 90)
        self.assertIsNone(results[0]["reset_at"])


class AccountQuotaTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name) / 'home'
        self.home.mkdir()
        self.token = os.urandom(12).hex()
        self.workspace = os.urandom(12).hex()
        for obj, name in ((usage_mod.http.client, 'HTTPSConnection'),
                          (usage_mod.subprocess, 'run'), (Path, 'home')):
            mock = patch.object(obj, name)
            setattr(self, 'mock_home' if name == 'home' else name, mock.start())
            self.addCleanup(mock.stop)
        self.conn = self.HTTPSConnection.return_value
        self.response = self.conn.getresponse.return_value
        self.response.status = 200
        self.window = dict(used_percent=10, reset_at=4102444800, limit_window_seconds=18000)
        self.wham()

    def test_codebuddy_discovery_credit_balance_and_privacy(self):
        path = self.home / 'CodeBuddyExtension/Data/Public/auth/Tencent-Cloud.coding-copilot.info'
        email = self.workspace + '@example.invalid'
        _write_json(path, dict(auth=dict(accessToken=self.token),
                               account=dict(userId=self.workspace, email=email)))
        env = {'XDG_DATA_HOME': str(self.home)}
        self.response.read.return_value = json.dumps(dict(data=dict(
            CycleRemainCapacity=3, CycleTotalCapacity=12, TotalCredits=50))).encode()
        with patch.object(sys, 'platform', 'linux'):
            row, = usage_mod.load_and_run_usage_probes(self.home, env=env)
        self.HTTPSConnection.assert_called_once_with('www.codebuddy.ai', timeout=5)
        args, kwargs = self.conn.request.call_args
        self.assertEqual(args, ('POST', '/billing/meter/get-user-resource-summary'))
        self.assertEqual(kwargs['body'], b'{}')
        self.assertEqual(kwargs['headers']['X-User-Id'], self.workspace)
        self.assertEqual(row['remaining_percent'], 25)
        self.assertEqual(row['credits_unit'], 'credits')
        self.assertIn('***', row['account_email'])
        for private in (email, self.token, self.workspace):
            self.assertNotIn(private, json.dumps(row))
        self.response.read.return_value = b'{"data":{"TotalCredits":0}}'
        row, = usage_mod.load_and_run_usage_probes(self.home, env={'CODEBUDDY_AUTH_STORE': str(path)})
        self.assertEqual(usage_mod.check_quota([row], 'codebuddy')[0], 'codebuddy balance exhausted')

    def test_codebuddy_inaccessible_auth_does_not_interrupt_discovery(self):
        folder = self.home / 'Library/Application Support/CodeBuddyExtension/Data/Public/auth'
        original = Path.is_file
        denied = set()

        def sandbox(path):
            if 'CodeBuddyExtension' in path.parts:
                denied.add(path)
                raise PermissionError
            return original(path)

        with patch.object(sys, 'platform', 'darwin'), patch.object(Path, 'is_file', sandbox):
            accounts, _, _ = usage_mod._discover_accounts(self.home, {})
            self.assertNotIn('codebuddy', [account.provider for account in accounts])
            self.assertIn(folder.resolve() / 'Tencent-Cloud.coding-copilot.info', denied)
            env = {'CODEBUDDY_AUTH_STORE': str(folder)}
            self.assertEqual(usage_mod.load_and_run_usage_probes(self.home, env=env), [])
            self.assertIn(folder.resolve(), denied)
        self.HTTPSConnection.assert_not_called()

    def test_codebuddy_empty_api_base_uses_auth_domain(self):
        path = self.home / 'auth.info'
        _write_json(path, dict(auth=dict(accessToken=self.token, domain='www.codebuddy.cn')))
        self.response.read.return_value = b'{"data":{"TotalCredits":"42"}}'
        env = {'CODEBUDDY_AUTH_FILE_PATH': str(path), 'CODEBUDDY_USAGE_API_BASE': ''}
        row, = usage_mod.load_and_run_usage_probes(self.home, env=env)
        self.HTTPSConnection.assert_called_once_with('www.codebuddy.cn', timeout=5)
        self.assertEqual((row['status'], row['balance']), ('ok', 42))

    def test_codebuddy_pool_priority_and_string_balances(self):
        path = self.home / 'auth.info'
        _write_json(path, dict(auth=dict(accessToken=self.token)))
        data = dict(Packages=[dict(CycleTotalCapacity='400', CycleRemainCapacity='300'),
                              dict(CycleTotalCapacity='600', CycleRemainCapacity='500')],
                    CreditGroups=[dict(CycleTotalCapacity='20', CycleRemainCapacity='10')],
                    TotalCredits='12.40')

        def fetch(code=0):
            self.response.read.return_value = json.dumps(dict(code=code, data=data)).encode()
            row, = usage_mod.load_and_run_usage_probes(self.home, env={'CODEBUDDY_AUTH_FILE_PATH': str(path)})
            return row

        row = fetch()
        self.assertEqual((row['credits_remaining'], row['credits_total'], row['remaining_percent']),
                         (800, 1000, 80))
        data['Packages'] = [dict(CycleTotalCapacity='0', CycleRemainCapacity='0')]
        self.assertEqual(fetch()['remaining_percent'], 50)
        data['CreditGroups'] = []
        row = fetch()
        self.assertEqual((row['balance'], row['unit'], row['remaining_percent']), (12.4, 'credits', None))
        self.assertEqual(fetch(1)['error'], 'invalid response')

    def test_credit_paths_and_hosts_are_restricted(self):
        file = self.home / 'auth.info'
        env = {'CODEBUDDY_AUTH_FILE_PATH': str(file)}
        for domain, base in [('codebuddy.ai.invalid', 'https://workbuddy.cn'),
                             ('codebuddy.cn', 'http://codebuddy.ai'),
                             ('workbuddy.ai', 'https://codebuddy.ai@invalid.test')]:
            _write_json(file, dict(auth=dict(accessToken=self.token, domain=domain)))
            usage_mod.load_and_run_usage_probes(self.home, env=dict(env, CODEBUDDY_USAGE_API_BASE=base))
        outside = self.home.parent / 'other'
        outside.mkdir()
        (outside / '.env').write_text('DEEPSEEK_API_KEY=' + self.token)
        file.rename(outside / file.name)
        env.update(DSH_HOME=str(outside), CODEBUDDY_AUTH_FILE_PATH=str(outside / file.name))
        self.assertEqual(usage_mod.load_and_run_usage_probes(self.home, env=env), [])
        self.HTTPSConnection.assert_not_called()

    def test_deepseek_balance_and_patch_mapping(self):
        folder = self.home / '.dsh'
        folder.mkdir()
        (folder / '.env').write_text('export DEEPSEEK_API_KEY="' + self.token + '"\n')
        self.response.read.return_value = b'{"is_available":true,"balance_infos":[{"currency":"USD","total_balance":"1.25"}]}'
        profiles = {'plain': dict(provider='dsh')}
        for name, value in [('official', 'deepseek-official'), ('other', 'fireworks'),
                            ('mixed', 'deepseek-official\n    provider: fireworks')]:
            file = self.home / (name + '.yaml')
            file.write_text('- id: agent-default-model\n  config:\n    provider: ' + value)
            profiles[name] = dict(provider='dsh', args=['--patch', str(file)])
        self.configure(profiles)
        targets = {}
        row, = usage_mod.load_and_run_usage_probes(self.home, targets_out=targets)
        self.HTTPSConnection.assert_called_once_with('api.deepseek.com', timeout=5)
        self.assertEqual(self.conn.request.call_args.args, ('GET', '/user/balance'))
        self.assertEqual((row['balance'], row['currency'], row['remaining_percent']), (1.25, 'USD', None))
        self.assertEqual(usage_mod.check_quota([row], 'deepseek', 10), ('', ''))
        for name in profiles:
            self.assertEqual(targets[name], ('deepseek' if name in ('official', 'plain') else 'dsh', None))

    def test_dsh_model_and_inline_patch_targets(self):
        profiles = {}
        folder = self.home / '.dsh'
        folder.mkdir()
        (folder / '.env').write_text('DEEPSEEK_API_KEY=' + self.token)
        for name, provider in [('first', 'fireworks'), ('second', 'deepseek-official'), ('missing', None)]:
            path = self.home / (name + '.yaml')
            if provider:
                path.write_text('- id: agent-default-model\n  config:\n    provider: ' + provider)
            profiles[name] = dict(provider='dsh', model=str(path))
        self.configure(profiles, providers={'dsh': dict(command=['dsh'], format='text', write_args=[],
                                                       model_args=['--patch', '{model}'])})
        for name, profile in profiles.items():
            expected = 'deepseek' if name == 'second' else 'dsh'
            for spec in (name, 'dsh/' + profile['model'], 'dsh:' + profile['model']):
                self.assertEqual(usage_mod.resolve_quota_target(spec, self.home), (expected, None))

    def test_deepseek_prefers_funded_currency(self):
        self.response.read.return_value = json.dumps(dict(is_available=True, balance_infos=[
            dict(currency='CNY', total_balance='0'), None, dict(currency='USD', total_balance='5')])).encode()
        rows = usage_mod.load_and_run_usage_probes(self.home, env={'DEEPSEEK_API_KEY': self.token})
        self.assertEqual([(r['currency'], r['balance']) for r in rows], [('USD', 5)])
        self.assertEqual(usage_mod.check_quota(rows, 'deepseek', 80), ('', ''))

    def test_dsh_probe_keeps_quota_limits_with_or_without_provider_hint(self):
        self.run.return_value.returncode = 0
        self.run.return_value.stdout = json.dumps(dict(provider='dsh', remaining_percent=10))
        for account, hint in ((None, 'dsh'), ('worker', 'dsh'), ('worker', None)):
            spec = dict(argv=[sys.executable])
            if hint:
                spec['provider'] = hint
            if account:
                spec['profile'] = account
            self.configure({'worker': dict(provider='dsh')}, usage_probes=[spec])
            targets = {}
            rows = usage_mod.load_and_run_usage_probes(self.home, include_builtin=False,
                        env={'DEEPSEEK_API_KEY': self.token}, targets_out=targets)
            self.assertEqual(targets['worker'], ('dsh', account))
            if not account:
                self.assertEqual(usage_mod.resolve_quota_target('dsh', targets=targets,
                                  env={'DEEPSEEK_API_KEY': self.token}), ('dsh', None))
            self.assertIn('limit 90%', usage_mod.check_quota(rows, 'dsh', account=account)[0])
            rows[0].update(label='weekly', reset_at=(usage_mod._utcnow() + timedelta(hours=1)).isoformat())
            self.assertEqual(usage_mod.check_quota(rows, 'dsh', account=account), ('', ''))
            self.assertIn('limit 75%', usage_mod.check_quota(rows, 'dsh', 75, account=account)[0])
            rows[0]['remaining_percent'] = 5
            self.assertIn('limit 95%', usage_mod.check_quota(rows, 'dsh', account=account)[0])

    def test_provider_wide_dsh_output_routes_plain_and_official_workers(self):
        path = self.home / 'official.yaml'
        path.write_text('- id: agent-default-model\n  config:\n    provider: deepseek-official')
        profiles = {'plain': dict(provider='dsh'), 'official': dict(provider='dsh', model=str(path))}
        env = {'DEEPSEEK_API_KEY': self.token}
        self.run.return_value.returncode = 0
        self.run.return_value.stdout = json.dumps(dict(provider='dsh', remaining_percent=10))
        argv = [sys.executable]
        for config in ([dict(argv=argv)], argv, [argv], {'custom': argv}):
            self.configure(profiles, usage_probes=config)
            targets = {}
            rows = usage_mod.load_and_run_usage_probes(self.home, include_builtin=False,
                                                       env=env, targets_out=targets)
            for name in ('plain', 'official', 'dsh', 'dsh/' + str(path)):
                target = usage_mod.resolve_quota_target(name, self.home, env, targets=targets)
                self.assertEqual(target, ('dsh', None))
            self.assertIn('limit 90%', usage_mod.check_quota(rows, 'dsh')[0])
            rows[0].update(label='weekly', reset_at=(usage_mod._utcnow() + timedelta(hours=1)).isoformat())
            self.assertEqual(usage_mod.check_quota(rows, 'dsh'), ('', ''))
            self.assertIn('limit 75%', usage_mod.check_quota(rows, 'dsh', 75)[0])
            rows[0]['remaining_percent'] = 5
            self.assertIn('limit 95%', usage_mod.check_quota(rows, 'dsh')[0])

    def test_bound_deepseek_output_keeps_official_balance(self):
        self.run.return_value.returncode = 0
        self.run.return_value.stdout = json.dumps(dict(provider='deepseek', remaining_percent=80))
        self.response.read.return_value = json.dumps(dict(is_available=True, balance_infos=[
            dict(currency='USD', total_balance='0')])).encode()
        for default in (True, False):
            key = {'DEEPSEEK_API_KEY': self.token}
            profile = dict(provider='dsh', env={} if default else key)
            self.configure({'worker': profile}, usage_probes=[dict(profile='worker', argv=[sys.executable])])
            targets = {}
            rows = usage_mod.load_and_run_usage_probes(self.home, env=key if default else {}, targets_out=targets)
            provider, account = usage_mod.resolve_quota_target('worker', targets=targets)
            self.assertEqual((provider, account), ('deepseek', None if default else 'worker'))
            self.assertEqual([row.get('account') for row in rows], [account, account])
            self.assertEqual(usage_mod.check_quota(rows, provider, account=account)[0], 'deepseek balance exhausted')

    def test_credit_clamping_and_shared_api_base(self):
        data = {'Packages': [dict(CycleTotalCapacity=total, CycleRemainCapacity=left)
                             for total, left in ((0, 100), (-10, 2), (100, -50), (100, 120))]}
        fields = usage_mod._codebuddy_credits(data)
        self.assertEqual((fields['credits_remaining'], fields['credits_total']), (100, 200))
        for left, expected in [(-50, 0), (120, 100)]:
            fields = usage_mod._credit_fields(dict(credits_remaining=left, credits_total=100))
            self.assertEqual(fields['credits_remaining'], expected)
        self.configure({'first': dict(provider='codebuddy', env={'CODEBUDDY_USAGE_API_BASE': 'https://workbuddy.ai'}),
                        'second': dict(provider='codebuddy')})
        account, = usage_mod._credit_accounts(usage_mod.load_profiles(self.home), self.home, {})
        self.assertEqual(account.api_base, 'https://workbuddy.ai')

    def test_external_credit_and_balance(self):
        self.run.return_value.returncode = 0
        for payload in (dict(remaining_credits=2, total_credits=8), dict(credits_remaining=2, credits_total=8)):
            self.run.return_value.stdout = json.dumps(dict(payload, provider='custom', unit='points'))
            row, = usage_mod.run_usage_probes([[sys.executable]])
            self.assertEqual((row['remaining_percent'], row['credits_unit']), (25, 'points'))
        self.run.return_value.stdout = json.dumps(dict(provider='custom', balance=1, is_available=False))
        row, = usage_mod.run_usage_probes([[sys.executable]])
        self.assertEqual(usage_mod.check_quota([row], 'custom', 80)[0], 'custom balance exhausted')

    def wham(self):
        self.response.read.return_value = json.dumps({'rate_limit': {
            'primary_window': self.window, 'secondary_window': dict(self.window, limit_window_seconds=604800)
        }}).encode()

    def configure(self, profiles, **options):
        _write_json(self.home / 'profiles.json', dict(profiles=profiles, **options))

    def jwt(self, user, workspace):
        claims = {'chatgpt_user_id': user, 'chatgpt_account_id': workspace}
        payload = json.dumps({'https://api.openai.com/auth': claims}).encode()
        return '.' + base64.urlsafe_b64encode(payload).decode().rstrip('=') + '.' + os.urandom(4).hex()

    def test_wham_contract_and_private_errors(self):
        read = usage_mod.read_codex_oauth_quota
        rows = read(self.token, self.workspace)
        self.HTTPSConnection.assert_called_once_with('chatgpt.com', timeout=5)
        self.conn.request.assert_called_once_with('GET', '/backend-api/wham/usage', headers={
            'Authorization': 'Bearer ' + self.token, 'ChatGPT-Account-Id': self.workspace})
        self.response.read.assert_called_once_with(65537)
        self.assertEqual([(r['label'], r['remaining_percent']) for r in rows], [('5h', 90), ('weekly', 90)])
        self.assertEqual(rows[0]['reset_at'], '2100-01-01T00:00:00Z')
        self.window['limit_window_seconds'] = 900
        self.wham()
        self.assertEqual(read(self.token)[0]['label'], '15m')
        self.assertNotIn('ChatGPT-Account-Id', self.conn.request.call_args.kwargs['headers'])
        for invalid in (True, -1, 101, float('nan'), float('inf')):
            self.window['used_percent'] = invalid
            self.wham()
            self.assertEqual(read(self.token)[0]['error'], 'invalid response')
        self.response.read.return_value = b' ' * 65537
        self.assertEqual(read(self.token)[0]['error'], 'response too large')
        for code in (401, 302):
            self.response.status = code
            self.conn.request.reset_mock()
            self.assertEqual(read(self.token)[0]['error'], 'HTTP %d' % code)
            self.conn.request.assert_called_once()

    def test_workspace_alone_never_merges_users_or_missing_claims(self):
        user = os.urandom(12).hex()
        _write_json(self.home / '.codex/auth.json', {'tokens': {'access_token': self.jwt(user, self.workspace)}})
        profiles = {}
        for name, owner, team in [('alias', user, self.workspace), ('other', user, os.urandom(12).hex()),
                                  ('team', os.urandom(12).hex(), self.workspace), ('unknown', '', self.workspace)]:
            path = self.home / name
            _write_json(path / 'auth.json', {'openai-codex': dict(type='oauth', access=self.jwt(owner, team))})
            profiles[name] = dict(provider='pi', model='openai-codex/model', env={'PI_CODING_AGENT_DIR': str(path)})
        profiles['duplicate'] = profiles['other']
        self.configure(profiles, default='other')
        rows = usage_mod.load_and_run_usage_probes(self.home)
        self.assertEqual(self.HTTPSConnection.call_count, 4)
        self.assertCountEqual([r.get('account') for r in rows if r['label'] == '5h'],
                              [None, 'other', 'team', 'unknown'])
        self.assertEqual(usage_mod.resolve_quota_target('duplicate', self.home), ('codex', 'other'))
        self.assertEqual(usage_mod.resolve_quota_target('alias', self.home), ('codex', None))

    def test_merged_live_precedence_and_clean_local_fallback(self):
        user = os.urandom(8).hex()
        _write_json(self.home / '.codex/auth.json', {'tokens': {'access_token': self.jwt(user, self.workspace)}})
        _write_json(self.home / '.pi/agent/auth.json', {'openai-codex': dict(
            type='oauth', access=self.jwt(user, self.workspace), accountId=self.workspace)})
        _write_json(self.home / '.codex/sessions/log.jsonl', {'rate_limits': {'primary': dict(used_percent=42)}})
        self.configure({'linked': dict(provider='pi', model='openai-codex/model')})
        for status, expected in ((200, [90, 90]), (401, [58])):
            self.response.status = status
            self.HTTPSConnection.reset_mock()
            rows = usage_mod.load_and_run_usage_probes(self.home, strict=True)
            self.assertEqual([r['remaining_percent'] for r in rows], expected)
            self.assertEqual(usage_mod.check_quota(rows, 'codex', 90), ('', ''))
            self.assertEqual(usage_mod.with_codex_local_resets(rows, self.home), rows)
            self.HTTPSConnection.assert_called_once()

    def test_mask_email_boundaries(self):
        for local, masked in [('a', '***'), ('ab', 'a***'), ('abc', 'a***c'),
                              ('abcd', 'ab***d'), ('alice', 'al***e')]:
            self.assertEqual(usage_mod._mask_email(local + '@example.org'), masked + '@example.org')
        for raw in (None, 42, '', 'abc', '@x', 'x@', 'a@@b', 'a b@x', 'a@x\n', 'a\x00b@x', 'a@\x7f'):
            self.assertIsNone(usage_mod._mask_email(raw))

    def test_codex_masked_email_sources(self):
        raw = 'alice@example.org'
        for source in ('access_token', 'id_token', 'access'):
            claims = {'email': raw}
            if source != 'id_token':
                claims = {'https://api.openai.com/profile': claims}
            token = '.' + base64.urlsafe_b64encode(json.dumps(claims).encode()).decode() + '.sig'
            if source == 'access':
                self.configure({'linked': dict(provider='pi', model='openai-codex/model')})
                _write_json(self.home / '.pi/agent/auth.json', {'openai-codex': dict(type='oauth', access=token)})
                (self.home / '.codex/sessions/log.jsonl').unlink()
            else:
                _write_json(self.home / '.codex/auth.json', {'tokens': {source: token}})
                _write_json(self.home / '.codex/sessions/log.jsonl', {'rate_limits': {'primary': dict(used_percent=10)}})
            rows = usage_mod.load_and_run_usage_probes(self.home)
            self.assertEqual({r['account_email'] for r in rows}, {'al***e@example.org'})
            self.assertNotIn(raw, str(rows))

    def test_claude_profile_merges_before_usage_and_fails_separately(self):
        self.configure({'linked': dict(provider='pi', model='anthropic/model')})
        _write_json(self.home / '.claude/.credentials.json', {'claudeAiOauth': {'accessToken': self.token}})
        _write_json(self.home / '.claude/.claude.json', {'oauthAccount': dict(
            accountUuid='user', organizationUuid='org', emailAddress='alice@example.org')})
        quota = b'{"five_hour":{"utilization":25}}'
        self.response.read.return_value = quota
        row, = usage_mod.load_and_run_usage_probes(self.home)
        self.assertEqual(row['account_email'], 'al***e@example.org')
        self.assertEqual([c.args[1] for c in self.conn.request.call_args_list], ['/api/oauth/usage'])
        _write_json(self.home / '.pi/agent/auth.json', {'anthropic': dict(type='oauth', access='second')})
        profile = b'{"account":{"uuid":"user","email":"alice@example.org"},"organization":{"uuid":"org"}}'
        self.conn.request.reset_mock()
        self.response.read.side_effect = [profile, quota, profile]
        row, = usage_mod.load_and_run_usage_probes(self.home)
        self.assertIsNone(row.get('account'))
        self.assertEqual(row['remaining_percent'], 75)
        self.assertNotIn('alice@example.org', str(row))
        self.assertEqual([c.args[1] for c in self.conn.request.call_args_list],
                         ['/api/oauth/profile', '/api/oauth/usage'])
        self.assertEqual(usage_mod.resolve_quota_target('linked', self.home), ('claude', None))
        self.response.read.side_effect = [TimeoutError(), quota, quota]
        rows = usage_mod.load_and_run_usage_probes(self.home)
        self.assertEqual([r.get('account') for r in rows], [None, 'linked'])
        self.assertNotIn('account_email', rows[1])

    def test_merged_claude_retries_pi_token_and_keeps_first_failure(self):
        self.configure({'linked': dict(provider='pi', model='anthropic/model')})
        _write_json(self.home / '.claude/.credentials.json', {'claudeAiOauth': {'accessToken': self.token}})
        _write_json(self.home / '.claude/.claude.json', {'oauthAccount': dict(accountUuid='u', organizationUuid='o')})
        _write_json(self.home / '.pi/agent/auth.json', {'anthropic': dict(type='oauth', access='second')})
        profile = b'{"account":{"uuid":"u"},"organization":{"uuid":"o"}}'
        self.response.read.side_effect = [profile, b'{"five_hour":{"utilization":25}}', profile]
        self.conn.getresponse.side_effect = [self.response, Mock(status=401), self.response,
                                             self.response, Mock(status=401), Mock(status=403)]
        row, = usage_mod.load_and_run_usage_probes(self.home, strict=True)
        self.assertEqual((row['status'], row['remaining_percent'], row.get('account')), ('ok', 75, None))
        self.assertEqual([c.kwargs['headers']['Authorization'] for c in self.conn.request.call_args_list
                          if c.args[1] == '/api/oauth/usage'], ['Bearer ' + self.token, 'Bearer second'])
        error, = usage_mod.load_and_run_usage_probes(self.home, strict=True)
        self.assertEqual(error['error'], 'HTTP 401')

    def test_claude_missing_organization_does_not_merge(self):
        self.configure({'linked': dict(provider='pi', model='anthropic/model')})
        _write_json(self.home / '.claude/.credentials.json', {'claudeAiOauth': {'accessToken': self.token}})
        _write_json(self.home / '.pi/agent/auth.json', {'anthropic': dict(type='oauth', access='second')})
        profile = b'{"account":{"uuid":"u"}}'
        quota = b'{"five_hour":{"utilization":25}}'
        self.response.read.side_effect = [profile, profile, quota, quota]
        rows = usage_mod.load_and_run_usage_probes(self.home)
        self.assertEqual([r.get('account') for r in rows], [None, 'linked'])

    def test_target_snapshot_replaces_stale_mapping_without_rediscovery(self):
        self.configure({'linked': dict(provider='pi', model='anthropic/model')})
        _write_json(self.home / '.pi/agent/auth.json', {'anthropic': dict(type='oauth', access=self.token)})
        self.response.read.return_value = b'{"five_hour":{"utilization":25}}'
        targets = {'stale': ('claude', None)}
        row, = usage_mod.load_and_run_usage_probes(self.home, targets_out=targets)
        self.assertNotIn('stale', targets)
        with patch.object(usage_mod, '_discover_accounts', side_effect=AssertionError):
            self.assertEqual(usage_mod.resolve_quota_target('linked', targets=targets),
                             ('claude', row['account']))

    def test_claude_profile_request_limits_and_privacy(self):
        read = usage_mod._read_claude_profile
        self.response.read.return_value = b'{"account":{"uuid":"user","email":"alice@example.org"},"organization":{"uuid":"org"}}'
        digest, masked = read(self.token, timeout=9)
        self.assertEqual(len(digest), 32)
        self.assertEqual(masked, 'al***e@example.org')
        self.HTTPSConnection.assert_called_once_with('api.anthropic.com', timeout=5)
        self.conn.request.assert_called_once_with('GET', '/api/oauth/profile', headers={
            'Authorization': 'Bearer ' + self.token, 'anthropic-beta': 'oauth-2025-04-20'})
        self.response.read.assert_called_once_with(65537)
        self.response.read.return_value += b' ' * 65537
        self.assertEqual(read(self.token), (None, None))
        self.response.status = 302
        self.conn.request.reset_mock()
        self.assertEqual(read(self.token, timeout=2), (None, None))
        self.conn.request.assert_called_once()
        self.HTTPSConnection.assert_called_with('api.anthropic.com', timeout=2)

    def test_claude_profile_rejects_external_link(self):
        outside = self.home.parent / 'outside.json'
        _write_json(outside, {'oauthAccount': {'emailAddress': 'alice@example.org'}})
        folder = self.home / '.claude'
        folder.mkdir()
        try:
            (folder / '.claude.json').symlink_to(outside)
        except OSError:
            self.skipTest('symlinks unavailable')
        with patch.object(Path, 'read_bytes') as read:
            self.assertEqual(usage_mod._local_claude_profile(folder, self.home), (None, None))
            read.assert_not_called()

    def test_claude_explicit_directory_and_pi_token(self):
        directory = self.home / 'extra'
        self.configure({'extra': dict(provider='claude', env={'CLAUDE_CONFIG_DIR': str(directory)}),
                        'linked': dict(provider='pi', model='anthropic/model')})
        _write_json(self.home / '.pi/agent/auth.json', {'anthropic': dict(type='oauth', access=self.token)})
        self.response.read.return_value = b'{"five_hour":{"utilization":25}}'
        with patch.object(usage_mod.sys, 'platform', 'darwin'):
            self.assertEqual(usage_mod.read_claude_local_quota(directory), [])
            row, = usage_mod.load_and_run_usage_probes(self.home)
            self.assertEqual((row['account'], row['remaining_percent']), ('linked', 75))
            self.assertEqual(usage_mod.resolve_quota_target('linked', self.home), ('claude', 'linked'))
            self.HTTPSConnection.reset_mock()
            _write_json(directory / '.credentials.json', {'claudeAiOauth': {'accessToken': self.token}})
            row, = usage_mod.load_and_run_usage_probes(self.home)
            self.assertEqual(row['account'], 'extra')
            self.HTTPSConnection.assert_called_once()
            self.run.assert_not_called()

    def test_isolation_rejects_external_directories_and_file_links(self):
        outside = self.home.parent / 'outside'
        _write_json(outside / 'auth.json', {'anthropic': dict(type='oauth', access=self.token)})
        profiles = {p: dict(provider=p, env={key: str(outside)}) for p, key in
                    [('pi', 'PI_CODING_AGENT_DIR'), ('codex', 'CODEX_HOME'),
                     ('claude', 'CLAUDE_CONFIG_DIR'), ('grok', 'GROK_HOME')]}
        self.configure(profiles)
        (self.home / '.claude').mkdir()
        (self.home / '.agy').mkdir()
        try:
            (self.home / '.claude/.credentials.json').symlink_to(outside / 'auth.json')
        except OSError:
            pass
        original = Path.read_bytes
        reads = []
        def record(path):
            reads.append(path.resolve())
            return original(path)
        with patch.object(Path, 'read_bytes', record), patch.object(usage_mod.sys, 'platform', 'darwin'):
            self.assertEqual(usage_mod.load_and_run_usage_probes(self.home), [])
        self.assertTrue(all(p.is_relative_to(self.home.resolve()) for p in reads))
        self.run.assert_not_called()
        self.HTTPSConnection.assert_not_called()

    def test_account_scoped_strict_and_unknown_failure_rescue(self):
        a = dict(provider='codex', account='a', status='ok', remaining_percent=5)
        b = dict(a, account='b', remaining_percent=90)
        entries = [a, b, dict(a, status='error', error='timeout')]
        check = usage_mod.check_quota
        self.assertIn('reached', check(entries, 'codex', account='a')[0])
        self.assertEqual(check(entries, 'codex', 90, account='b'), ('', ''))
        entries.append(dict(status='error', error='timeout'))
        self.assertIn('timeout', check(entries, 'codex', 90, account='b')[0])
        self.configure({'b': dict(provider='codex', env={'CODEX_HOME': str(self.home / 'b')})})
        _write_json(self.home / 'b/auth.json', {'tokens': {'access_token': self.token}})
        with patch.object(usage_mod, 'run_usage_probes', return_value=entries):
            rows = usage_mod.load_and_run_usage_probes(self.home, strict=True)
        self.assertFalse(check(rows, 'codex', 90, account='b')[0])
        self.assertTrue(any(r.get('name') == 'codex-local' and r.get('account') == 'b' for r in rows))

    def test_default_probe_does_not_hide_additional_logs_or_oauth(self):
        profiles = {}
        for name in ('local', 'remote'):
            path = self.home / name
            profiles[name] = dict(provider='codex', env={'CODEX_HOME': str(path)}, account_label='same')
            _write_json(path / 'auth.json', {'tokens': {'access_token': self.token}})
        _write_json(self.home / 'local/sessions/log.jsonl', {'rate_limits': {
            'primary': dict(used_percent=35), 'secondary': dict(used_percent=40, resets_at=1)}})
        self.configure(profiles, usage_probes=[dict(argv=[sys.executable])])
        self.run.return_value.returncode = 0
        self.run.return_value.stdout = json.dumps(dict(provider='codex', remaining_percent=5))
        rows = usage_mod.load_and_run_usage_probes(self.home)
        self.assertEqual([r.get('account') for r in rows], [None, 'local', 'remote', 'remote'])
        self.assertEqual(rows[1]['account_label'], 'same')
        self.assertEqual(rows[1]['account_label'], rows[2]['account_label'])
        screen = usage_mod.with_codex_local_resets(rows, self.home)
        self.assertEqual([r['remaining_percent'] for r in screen], [5, 65, 100, 90, 90])
        self.HTTPSConnection.assert_called_once()

    def test_probe_labels_alias_and_stderr(self):
        extra = dict(provider='codex', env={'CODEX_HOME': str(self.home / 'extra')}, account_label='shared')
        spec = dict(argv=[sys.executable], account_label=' shared ')
        self.configure({'first': extra, 'second': extra}, default='second',
                       usage_probes=[spec, dict(spec, profile=' first ')])
        self.run.return_value.returncode = 0
        self.run.return_value.stdout = json.dumps(dict(provider='codex', remaining_percent=50))
        default, other = usage_mod.load_and_run_usage_probes(self.home)
        self.assertNotIn('account', default)
        self.assertEqual(other['account'], 'second')
        self.assertEqual(default['account_label'], 'shared')
        self.assertEqual(other['account_label'], default['account_label'])
        self.run.return_value.returncode = 9
        self.run.return_value.stderr = self.token
        row, = usage_mod.run_usage_probes([dict(spec, profile='a\nb', account_label='x' * 41)])
        self.assertEqual(row['error'], 'exit code 9')
        self.assertNotIn('account', row)
        self.assertNotIn('account_label', row)
        self.assertNotIn(self.token, str(row))

    def test_unlinked_profiles_use_provider_quota_unless_scoped(self):
        for provider in ('generic', 'gemini', 'pi'):
            with self.subTest(provider=provider):
                names = ['shared', 'private', 'long-' + 'x' * 45]
                profiles = {name: dict(provider=provider) for name in names}
                spec = dict(argv=[sys.executable])
                self.configure(profiles, usage_probes=[spec] + [dict(spec, profile=n) for n in names[1:]])
                self.run.side_effect = [Mock(returncode=0, stdout=json.dumps(
                    dict(provider=provider, remaining_percent=left))) for left in (5, 80, 5)]
                rows = usage_mod.load_and_run_usage_probes(self.home, include_builtin=False)
                self.assertEqual([r.get('account') for r in rows], [None] + names[1:])
                for name, account in zip(names, [None] + names[1:]):
                    self.assertEqual(usage_mod.resolve_quota_target(name, self.home), (provider, account))
                    for maximum in (None, 90):
                        reason, _ = usage_mod.check_quota(rows, provider, maximum, account=account)
                        if name == 'private':
                            self.assertFalse(reason)
                        else:
                            self.assertIn('95% used', reason)

    def test_named_probe_replaces_default_account_quota(self):
        spec = dict(argv=[sys.executable], profile='worker')
        for provider in ('codex', 'claude', 'grok'):
            with self.subTest(provider=provider):
                self.configure({'worker': dict(provider=provider)}, usage_probes=[spec])
                self.run.return_value.returncode = 0
                self.run.return_value.stdout = json.dumps(dict(provider=provider, remaining_percent=5))
                with patch.object(usage_mod, '_read_account', return_value=[]) as builtin:
                    rows = usage_mod.load_and_run_usage_probes(self.home)
                row, = rows
                self.assertNotIn('account', row)
                self.assertNotIn(provider, [call.args[0].provider for call in builtin.call_args_list])
                reason, _ = usage_mod.check_quota(rows, provider, 90, account=None)
                self.assertIn('95% used', reason)

    def test_named_probe_keeps_long_unregistered_profile(self):
        name = 'worker-' + 'x' * 45
        spec = dict(argv=[sys.executable], profile=name)
        self.run.return_value.returncode = 0
        self.run.return_value.stdout = json.dumps(dict(provider='generic', remaining_percent=5))
        row, = usage_mod.run_usage_probes([spec], targets={'other': ('generic', None)})
        self.assertEqual(row['account'], name)

    def test_explicit_claude_folder_without_credentials_on_macos(self):
        self.mock_home.return_value = self.home
        options = {'CLAUDE_CONFIG_DIR': str(self.home / 'custom')}
        with patch.object(sys, 'platform', 'darwin'), patch.object(usage_mod, 'load_usage_probes', return_value=[]):
            self.assertEqual(usage_mod.read_claude_local_quota(claude_home=self.home / 'custom'), [])
            for shell in (True, False):
                profiles = {} if shell else {'work': dict(provider='claude', env=options)}
                with patch.object(usage_mod, '_quota_profiles', return_value=(profiles, None)):
                    accounts, _, _ = usage_mod._discover_accounts(None, options if shell else {})
                account, = [a for a in accounts if a.provider == 'claude' and a.default == shell]
                self.run.reset_mock()
                row, = usage_mod._read_account(account, 1, {})
                self.assertEqual(row, usage_mod._probe_error('claude-local', 'keychain unavailable', provider='claude'))
                self.run.assert_not_called()

    def test_pi_accounts_follow_their_provider_defaults(self):
        self.configure({'worker': dict(provider='pi')})
        _write_json(self.home / '.pi/agent/auth.json', {
            key: dict(type='oauth', access=self.token) for key in ('openai-codex', 'anthropic')})
        accounts, _, _ = usage_mod._discover_accounts(self.home, {})
        self.assertEqual([(a.provider, a.default) for a in accounts[:4]],
                         [('codex', True), ('codex', False), ('claude', True), ('claude', False)])

    def test_usage_reference_describes_probe_scope_and_keychain(self):
        reference = Path(usage_mod.__file__).resolve().parents[2] / 'reference.md'
        limits = reference.read_text(encoding='utf-8').split('## Usage limits', 1)[1].split('\n## ', 1)[0]
        self.assertIn('provider-wide default quota', limits)
        self.assertIn('only to the named profile', limits)
        self.assertIn('never the default keychain', limits)

    def test_pi_requires_unambiguous_global_oauth(self):
        _write_json(self.home / '.pi/agent/auth.json', {'openai-codex': dict(type='oauth', access=self.token),
                                                       'anthropic': dict(type='api_key', access=self.token)})
        base = dict(provider='pi', model='openai-codex/model')
        profiles = {'explicit': base, 'short': dict(base, model='model'),
                    'key': dict(base, model='anthropic/model'), 'custom': dict(provider='custom')}
        for flag in ('--model', '--api-key', '--provider'):
            profiles[flag] = dict(base, args=[flag + '=override'])
        self.configure(profiles)
        resolve = usage_mod.resolve_quota_target
        self.assertEqual(resolve('explicit', self.home), ('codex', 'explicit'))
        self.assertEqual(resolve('custom', self.home), ('custom', None))
        for name in ('short', 'key', '--model', '--api-key', '--provider'):
            self.assertEqual(resolve(name, self.home), ('pi', None))


if __name__ == "__main__":
    unittest.main()


class UsagePartialFieldsTests(unittest.TestCase):
    def test_only_partly_known_fields_are_listed(self):
        full = {'input_tokens': 1, 'output_tokens': 2}
        self.assertEqual(usage_mod._build_bucket([full, {'input_tokens': 3}])['partial_fields'],
                         ['output_tokens'])
        self.assertNotIn('partial_fields', usage_mod._build_bucket([full, full]))
        self.assertNotIn('partial_fields', usage_mod._build_bucket([]))


class CodexLocalQuotaTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.codex_home = Path(self.tmp.name) / "codex"
        self.sessions = self.codex_home / "sessions" / "2026" / "12" / "29"
        self.sessions.mkdir(parents=True)
        self.now = datetime(2026, 12, 29, 12, 0, 0, tzinfo=timezone.utc)

    def test_reads_latest_codex_5h_and_weekly_limits(self):
        future_5h = int((self.now + timedelta(hours=3)).timestamp())
        future_wk = int((self.now + timedelta(days=4)).timestamp())
        rollout = self.sessions / "rollout-new.jsonl"
        rollout.write_text(
            "not json\n"
            + json.dumps({
                "type": "event_msg",
                "payload": {
                    "type": "token_count",
                    "rate_limits": {
                        "primary": {"used_percent": 12.5, "window_minutes": 300, "resets_at": future_5h},
                        "secondary": {"used_percent": 30.0, "window_minutes": 10080, "resets_at": future_wk},
                    },
                },
            }) + "\n",
            encoding="utf-8",
        )
        entries = usage_mod.read_codex_local_quota(codex_home=self.codex_home, now=self.now)
        self.assertEqual(len(entries), 2)
        self.assertEqual(entries[0]["provider"], "codex")
        self.assertEqual(entries[0]["label"], "5h")
        self.assertEqual(entries[0]["remaining_percent"], 87.5)
        self.assertEqual(entries[1]["label"], "weekly")
        self.assertEqual(entries[1]["remaining_percent"], 70.0)

    def test_codex_millisecond_and_invalid_reset_times(self):
        rollout = self.sessions / 'rollout.jsonl'

        def read(reset):
            window = dict(used_percent=10, resets_at=reset)
            rollout.write_text(json.dumps({'rate_limits': {'primary': window}}), encoding='utf-8')
            return usage_mod.read_codex_local_quota(self.codex_home, now=self.now)

        future = int(self.now.timestamp()) + 3600
        self.assertEqual(read(future * 1000)[0]['reset_at'], '2026-12-29T13:00:00Z')
        self.assertEqual(read((future - 7200) * 1000), [])
        for value in (10**30, -10**30, float('nan'), float('inf'), float('-inf'), 'bad', True, None):
            with self.subTest(value=value):
                self.assertEqual(read(value), [usage_mod._probe_error(
                    'codex-local', 'invalid response', provider='codex')])

    def test_skips_expired_windows_and_missing_dir(self):
        past = int((self.now - timedelta(minutes=5)).timestamp())
        future = int((self.now + timedelta(hours=1)).timestamp())
        rollout = self.sessions / "rollout-expired.jsonl"
        rollout.write_text(
            json.dumps({
                "rate_limits": {
                    "primary": {"used_percent": 95.0, "window_minutes": 300, "resets_at": past},
                    "secondary": {"used_percent": 20.0, "window_minutes": 10080, "resets_at": future},
                }
            }) + "\n",
            encoding="utf-8",
        )
        entries = usage_mod.read_codex_local_quota(codex_home=self.codex_home, now=self.now)
        self.assertEqual(len(entries), 1)
        self.assertEqual(entries[0]["label"], "weekly")
        self.assertEqual(entries[0]["remaining_percent"], 80.0)
        self.assertEqual(usage_mod.read_codex_local_quota(codex_home=Path(self.tmp.name) / "missing"), [])

    def test_estimated_codex_reset_is_for_display_only(self):
        past = int((self.now - timedelta(days=3000)).timestamp())
        rollout = self.sessions / 'rollout.jsonl'
        window = dict(used_percent=99, window_minutes=300, resets_at=past)
        rollout.write_text(json.dumps({'rate_limits': {'primary': window}}), encoding='utf-8')
        entry, = usage_mod.read_codex_local_quota(self.codex_home, now=self.now, estimate_reset=True)
        self.assertEqual((entry['remaining_percent'], entry['reset_at']), (100.0, None))
        home = Path(self.tmp.name) / 'home'
        home.mkdir()
        _write_json(home / 'profiles.json', {'profiles': {}})
        with patch.dict(os.environ, CODEX_HOME=str(self.codex_home), LITEORCHE_HOME=str(home)):
            from liteorche import cli
            self.assertEqual(cli._with_codex_resets([]), [entry])
            self.assertEqual(usage_mod.read_codex_local_quota(), [])
            with patch.object(usage_mod, 'load_usage_probes', return_value={}), \
                    patch.object(usage_mod, 'read_claude_local_quota', return_value=[]), \
                    patch.object(usage_mod, 'read_agy_local_quota', return_value=[]), \
                    patch.object(usage_mod, 'read_grok_local_quota', return_value=[]), \
                    patch.object(usage_mod, '_credit_accounts', return_value=[]):
                self.assertEqual(usage_mod.load_and_run_usage_probes(timeout=5, strict=True), [])

    def test_load_and_run_appends_codex_local_only_when_no_ok_codex_probe(self):
        home = Path(self.tmp.name) / "home"
        home.mkdir()
        _write_json(home / "profiles.json", {"profiles": {}})
        fake_local = [{
            "name": "codex-local", "status": "ok", "provider": "codex",
            "remaining_percent": 88.0, "reset_at": None, "label": "5h",
        }]
        with patch.object(usage_mod, "read_codex_local_quota", return_value=fake_local):
            results = usage_mod.load_and_run_usage_probes(home=home, timeout=5)
        self.assertEqual(results, fake_local)
