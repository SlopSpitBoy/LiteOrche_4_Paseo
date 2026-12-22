import contextlib
import hashlib
import io
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "skills" / "orche" / "scripts"))
import orche_helper as oh  # noqa: E402


class FakePaseo:
    def __init__(self, replies=None, ls_items=None, send_fail=False):
        self.calls = []
        self.agents = {}
        self.replies = dict(replies or {})
        self.ls_items = list(ls_items or [])
        self.send_fail = send_fail
        self.counter = 0
        self.wait_status = "idle"

    @staticmethod
    def _labels(args):
        return [
            args[i + 1] for i, item in enumerate(args)
            if item == "--label" and i + 1 < len(args)
        ]

    def __call__(self, *args, expect_json=True):
        self.calls.append(args)
        cmd = args[0]
        if cmd == "run":
            labels = self._labels(args)
            step = next(
                (label.split("=", 1)[1] for label in labels
                 if label.startswith("orche_step=")), "unknown")
            self.counter += 1
            aid = f"agent-{step}-{self.counter}"
            self.agents[aid] = step
            return aid
        if cmd == "wait":
            return {"status": self.wait_status}
        if cmd == "logs":
            aid = args[-1]
            step = self.agents.get(aid, "unknown")
            reply = self.replies.get(step)
            if reply is None:
                if step.endswith("-rev1"):
                    reply = f"ID: {step}\nStatus: pass\nFindings: none"
                else:
                    reply = (
                        f"ID: {step}\nStatus: done\nChanged: x\n"
                        "Verification: pass\nChecks: ok\nNotes: none"
                    )
            return {"items": [
                {"type": "user_message", "text": "q"},
                {"type": "assistant_message", "text": reply},
            ]}
        if cmd == "archive":
            return ""
        if cmd == "send":
            if self.send_fail:
                raise SystemExit(1)
            return ""
        if cmd == "ls":
            return self.ls_items
        raise AssertionError(f"unexpected paseo call: {args}")


class FakeProc:
    def __init__(self, returncode=0, stdout="", stderr=""):
        self.returncode = returncode
        self.stdout = stdout
        self.stderr = stderr


class HelperTestBase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def write_plan(self, steps, cwd=None, name="plan.json"):
        plan = {"cwd": str(cwd or self.dir), "steps": steps}
        path = self.dir / name
        path.write_text(json.dumps(plan, ensure_ascii=False), encoding="utf-8")
        return path

    @staticmethod
    def step(sid="S1", **overrides):
        base = {
            "step_id": sid, "title": f"Title {sid}", "provider": "p/model",
            "brief": f"Implement {sid}", "allow": ["src/a.py"],
        }
        base.update(overrides)
        return base


class CapOutputTest(HelperTestBase):
    def test_short_unchanged(self):
        self.assertEqual(oh.cap_output("hello", 100), "hello")

    def test_long_truncated_and_saved(self):
        text = "a" * 500
        log_path = self.dir / "full.log"
        out = oh.cap_output(text, limit=100, log_path=log_path)
        self.assertLessEqual(len(out.encode("utf-8")), 100)
        self.assertIn("[truncated; full log:", out)
        self.assertEqual(log_path.read_text(encoding="utf-8"), text)

    def test_default_log_path_when_omitted(self):
        out = oh.cap_output("b" * 4000)
        self.assertLessEqual(len(out.encode("utf-8")), 3072)
        self.assertIn("full log:", out)


class PeekTest(HelperTestBase):
    def run_peek(self, args):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            oh.cmd_peek(args)
        return out.getvalue(), err.getvalue()

    def test_line_limit_200(self):
        path = self.dir / "many.txt"
        path.write_text("\n".join(f"line{i}" for i in range(1, 301)), encoding="utf-8")
        out, _ = self.run_peek(oh.argparse.Namespace(file=str(path), start=1, lines=500))
        self.assertIn("1: line1", out)
        self.assertIn("200: line200", out)
        self.assertNotIn("201:", out)
        self.assertIn("[peek truncated]", out)

    def test_start_offset(self):
        path = self.dir / "lines.txt"
        path.write_text("\n".join(f"row{i}" for i in range(1, 11)), encoding="utf-8")
        out, _ = self.run_peek(oh.argparse.Namespace(file=str(path), start=5, lines=2))
        self.assertIn("5: row5\n6: row6\n", out)
        out2, _ = self.run_peek(oh.argparse.Namespace(file=str(path), start=9, lines=2))
        self.assertEqual(out2, "9: row9\n10: row10\n")

    def test_8kb_limit(self):
        path = self.dir / "wide.txt"
        path.write_text("\n".join("x" * 500 for _ in range(100)), encoding="utf-8")
        out, _ = self.run_peek(oh.argparse.Namespace(file=str(path), start=1, lines=200))
        self.assertLessEqual(len(out.encode("utf-8")), 8192)
        self.assertIn("[peek truncated]", out)

    def test_8kb_boundary_always_has_truncated_note(self):
        path = self.dir / "edge.txt"
        path.write_text("\n".join("x" * 4092 for _ in range(3)), encoding="utf-8")
        out, _ = self.run_peek(oh.argparse.Namespace(file=str(path), start=1, lines=200))
        self.assertLessEqual(len(out.encode("utf-8")), 8192)
        self.assertIn("[peek truncated]", out)

    def test_binary_and_missing(self):
        binary = self.dir / "bin.dat"
        binary.write_bytes(b"\x00\x01\x02")
        with self.assertRaises(SystemExit) as ctx:
            self.run_peek(oh.argparse.Namespace(file=str(binary), start=1, lines=10))
        self.assertEqual(ctx.exception.code, 2)
        with self.assertRaises(SystemExit) as ctx:
            self.run_peek(oh.argparse.Namespace(file=str(self.dir / "nope.txt"), start=1, lines=10))
        self.assertEqual(ctx.exception.code, 2)


class AskTest(HelperTestBase):
    def test_prompt_and_2kb_cap(self):
        fake = FakePaseo(replies={"unknown": "evidence " + "z" * 5000})
        fake_agents = {}

        def run_side(*args, expect_json=True):
            if args[0] == "run":
                aid = "agent-ask-1"
                fake_agents[aid] = "unknown"
                fake.calls.append(args)
                return aid
            if args[0] == "logs":
                fake.calls.append(args)
                return {"items": [
                    {"type": "user_message", "text": "q"},
                    {"type": "assistant_message", "text": "evidence " + "z" * 5000},
                ]}
            return fake(*args, expect_json=expect_json)

        question_file = self.dir / "q.txt"
        question_file.write_text("Where is cap_output defined?", encoding="utf-8")
        out = io.StringIO()
        with mock.patch.object(oh, "run_paseo", side_effect=run_side), \
                contextlib.redirect_stdout(out):
            oh.cmd_ask(oh.argparse.Namespace(
                run_id="r1", provider="p/m", thinking="low", cwd=str(self.dir),
                timeout=180, question=f"@{question_file}"))
        printed = out.getvalue().rstrip("\n")
        self.assertLessEqual(len(printed.encode("utf-8")), 2048)
        self.assertIn("[truncated; full log:", printed)
        run_calls = [c for c in fake.calls if c[0] == "run"]
        self.assertEqual(len(run_calls), 1)
        brief = run_calls[0][run_calls[0].index("--") + 1]
        self.assertIn("Where is cap_output defined?", brief)
        self.assertIn("file:line", brief)
        self.assertIn("Unverified:", brief)
        self.assertIn("read-only", brief.lower())
        self.assertTrue(any(c[0] == "archive" for c in fake.calls))

    def ask_args(self):
        return oh.argparse.Namespace(
            run_id="r1", provider="p/m", thinking=None, cwd=str(self.dir),
            timeout=30, question="What is this?")

    def test_empty_reply_and_worker_error_fail(self):
        for wait_status, reply, code, needle in [
            ("idle", "   ", 1, "empty reply"),
            ("failed", "unused", 1, "worker status: failed"),
            ("error", "unused", 1, "worker status: error"),
        ]:
            calls = []

            def run_side(*args, expect_json=True):
                calls.append(args)
                if args[0] == "run":
                    return "agent-ask-1"
                if args[0] == "wait":
                    return {"status": wait_status}
                if args[0] == "logs":
                    return {"items": [
                        {"type": "user_message", "text": "q"},
                        {"type": "assistant_message", "text": reply},
                    ]}
                if args[0] == "archive":
                    return ""
                raise AssertionError(args)

            out, err = io.StringIO(), io.StringIO()
            with mock.patch.object(oh, "run_paseo", side_effect=run_side), \
                    contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                with self.assertRaises(SystemExit) as ctx:
                    oh.cmd_ask(self.ask_args())
            self.assertEqual(ctx.exception.code, code)
            self.assertEqual(out.getvalue(), "")
            self.assertIn(needle, err.getvalue())

    def test_truncation_preserves_unverified_line(self):
        long_reply = "finding " + ("q" * 4000) + "\nUnverified: line 42 not checked"

        def run_side(*args, expect_json=True):
            if args[0] == "run":
                return "agent-ask-1"
            if args[0] == "wait":
                return {"status": "idle"}
            if args[0] == "logs":
                return {"items": [
                    {"type": "user_message", "text": "q"},
                    {"type": "assistant_message", "text": long_reply},
                ]}
            if args[0] == "archive":
                return ""
            raise AssertionError(args)

        out = io.StringIO()
        with mock.patch.object(oh, "run_paseo", side_effect=run_side), \
                contextlib.redirect_stdout(out):
            oh.cmd_ask(self.ask_args())
        printed = out.getvalue().rstrip("\n")
        self.assertLessEqual(len(printed.encode("utf-8")), 2048)
        self.assertIn("[truncated; full log:", printed)
        self.assertTrue(printed.endswith("Unverified: line 42 not checked"))


class DryRunTest(HelperTestBase):
    def test_dry_run_table_without_execution(self):
        plan = self.write_plan([
            self.step("S1", verify_cmd="python3 -m unittest", review=True,
                      review_provider="r/model", checkpoint=True),
            self.step("S2"),
        ])
        state = self.dir / "state.json"
        out = io.StringIO()
        with mock.patch.object(oh, "run_paseo", side_effect=AssertionError("no calls")), \
                contextlib.redirect_stdout(out):
            oh.cmd_run(oh.argparse.Namespace(
                plan=plan, state=state, run_id=None, dry_run=True, notify_agent=None))
        text = out.getvalue()
        self.assertIn("STEP | PROFILE | VERIFY | REVIEW | CHECKPOINT", text)
        self.assertIn("S1", text)
        self.assertIn("python3 -m unittest", text)
        self.assertIn("yes (r/model)", text)
        self.assertIn("yes", text)
        self.assertFalse(state.exists())

    def test_schema_validation(self):
        plan = self.write_plan([self.step("S1", review=True)])
        with self.assertRaises(ValueError):
            oh.Run(plan, self.dir / "state.json")
        plan2 = self.write_plan([self.step("S1"), self.step("S1")], name="plan2.json")
        with self.assertRaises(ValueError):
            oh.Run(plan2, self.dir / "state2.json")


class RunFlowTest(HelperTestBase):
    def make_run(self, steps, fake, verify_codes=None, check_changes=None, state_name="state.json",
                 snapshot_values=None, check_handler=None):
        plan = self.write_plan(steps)
        state = self.dir / state_name
        verify_codes = list(verify_codes or [0] * 100)
        check_changes = list(check_changes or [])
        snapshot_values = list(snapshot_values or [
            {"git": True, "head": "h0", "files": {}}])
        subprocess_calls = []
        check_calls = []

        def subprocess_side(cmd, **kwargs):
            subprocess_calls.append((cmd, kwargs))
            rc = verify_codes.pop(0) if verify_codes else 0
            return FakeProc(rc, stdout="ok", stderr="")

        def snapshot_side(*args, **kwargs):
            if len(snapshot_values) > 1:
                return snapshot_values.pop(0)
            return snapshot_values[0]

        def check_side(*args, **kwargs):
            check_calls.append(args)
            if check_handler is not None:
                return check_handler(args)
            if check_changes:
                return check_changes.pop(0)
            return ([], 0, "")

        patches = [
            mock.patch.object(oh, "run_paseo", side_effect=fake),
            mock.patch.object(oh, "snapshot", side_effect=snapshot_side),
            mock.patch.object(oh, "check_files", side_effect=check_side),
            mock.patch.object(oh.subprocess, "run", side_effect=subprocess_side),
        ]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)
        run = oh.Run(plan, state)
        run._test_subprocess_calls = subprocess_calls
        run._test_check_calls = check_calls
        run._test_verify_codes = verify_codes
        return run, state

    def make_state(self, plan, run_id, steps, snapshots=None, fix_snapshots=None):
        raw = plan.read_bytes()
        state = self.dir / "state.json"
        state.write_text(json.dumps({
            "run_id": run_id, "plan_sha256": hashlib.sha256(raw).hexdigest(),
            "verify_baseline": {}, "snapshots": snapshots or {},
            "fix_snapshots": fix_snapshots or {},
            "notified": False, "notify_error": "", "finished": False, "stop_reason": "",
            "steps": steps,
        }), encoding="utf-8")
        return state

    def row(self, **overrides):
        row = oh.Run._new_row()
        row.update(overrides)
        return row

    def test_sequential_engine_verify_and_test_change_flag(self):
        fake = FakePaseo()
        run, state = self.make_run(
            [self.step("S1", verify_cmd="echo ok"),
             self.step("S2", verify_cmd="echo ok")],
            fake,
            verify_codes=[0, 0, 0, 0],
            check_changes=[
                (["src/a.py", "tests/test_a.py"], 0, ""),
                (["src/a.py"], 0, ""),
            ],
        )
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            rc = run.execute()
        self.assertEqual(rc, 0)
        saved = json.loads(state.read_text(encoding="utf-8"))
        self.assertEqual(saved["steps"]["S1"]["status"], "DONE")
        self.assertEqual(saved["steps"]["S2"]["status"], "DONE")
        self.assertEqual(saved["steps"]["S1"]["tests_changed"], ["tests/test_a.py"])
        self.assertEqual(saved["steps"]["S1"]["verify_rc"], 0)
        self.assertEqual(saved["verify_baseline"], {"S1": "pass", "S2": "pass"})
        self.assertIn("TESTS_CHANGED: tests/test_a.py", out.getvalue())
        self.assertIn("ALL_DONE", out.getvalue())
        verify_calls = [c for c in fake.calls if c[0] == "run"]
        self.assertEqual(len(verify_calls), 2)

    def test_review_needs_fix_single_fix_and_reverify(self):
        fake = FakePaseo(replies={
            "S1-rev1": "ID: S1-rev1\nStatus: needs-fix\nFindings: bug at src/a.py:1",
        })
        run, state = self.make_run(
            [self.step("S1", verify_cmd="echo ok", review=True,
                       review_provider="r/model")],
            fake,
            verify_codes=[0, 0, 0],
            check_changes=[
                (["src/a.py"], 0, ""),
                (["src/a.py"], 0, ""),
            ],
        )
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            rc = run.execute()
        self.assertEqual(rc, 0)
        saved = json.loads(state.read_text(encoding="utf-8"))
        self.assertEqual(saved["steps"]["S1"]["status"], "DONE")
        self.assertEqual(saved["steps"]["S1"]["review_status"], "needs-fix")
        launched = []
        for call in fake.calls:
            if call[0] == "run":
                labels = FakePaseo._labels(call)
                step = next(l.split("=", 1)[1] for l in labels if l.startswith("orche_step="))
                launched.append((step, call[call.index("--") + 1]))
        self.assertEqual([s for s, _ in launched], ["S1", "S1-rev1", "S1-fix1"])
        fix_brief = launched[2][1]
        self.assertIn("bug at src/a.py:1", fix_brief)
        self.assertIn("Implement S1", fix_brief)
        self.assertEqual(saved["steps"]["S1"]["verify_rc"], 0)

    def test_fix_verify_failure_stops_immediately(self):
        fake = FakePaseo(replies={
            "S1-rev1": "ID: S1-rev1\nStatus: needs-fix\nFindings: bug",
        })
        run, state = self.make_run(
            [self.step("S1", verify_cmd="echo ok", review=True,
                       review_provider="r/model")],
            fake,
            verify_codes=[0, 0, 1],
            check_changes=[(["src/a.py"], 0, ""), (["src/a.py"], 0, "")],
        )
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            rc = run.execute()
        self.assertEqual(rc, 1)
        saved = json.loads(state.read_text(encoding="utf-8"))
        self.assertEqual(saved["steps"]["S1"]["status"], "FAILED")
        self.assertIn("verify_cmd failed", saved["steps"]["S1"]["error"])
        run_calls = [c for c in fake.calls if c[0] == "run"]
        self.assertEqual(len(run_calls), 3)

    def test_checkpoint_and_resume_without_duplicate(self):
        fake = FakePaseo()
        run, state = self.make_run(
            [self.step("S1", checkpoint=True), self.step("S2")],
            fake,
            check_changes=[(["src/a.py"], 0, ""), (["src/a.py"], 0, "")],
        )
        out1 = io.StringIO()
        with contextlib.redirect_stdout(out1):
            rc1 = run.execute(notify_agent="coord")
        self.assertEqual(rc1, 0)
        saved = json.loads(state.read_text(encoding="utf-8"))
        self.assertEqual(saved["steps"]["S1"]["status"], "DONE")
        self.assertEqual(saved["steps"]["S2"]["status"], "pending")
        self.assertIn("CHECKPOINT: S1", out1.getvalue())
        sends = [c for c in fake.calls if c[0] == "send"]
        self.assertEqual(len(sends), 1)

        run2 = oh.Run(self.write_plan(
            [self.step("S1", checkpoint=True), self.step("S2")], name="plan.json"),
            state)
        out2 = io.StringIO()
        with contextlib.redirect_stdout(out2):
            rc2 = run2.execute(notify_agent="coord")
        self.assertEqual(rc2, 0)
        saved = json.loads(state.read_text(encoding="utf-8"))
        self.assertEqual(saved["steps"]["S2"]["status"], "DONE")
        self.assertIn("ALL_DONE", out2.getvalue())
        s1_launches = [
            c for c in fake.calls
            if c[0] == "run" and "orche_step=S1" in FakePaseo._labels(c)
        ]
        self.assertEqual(len(s1_launches), 1)
        self.assertEqual(len([c for c in fake.calls if c[0] == "send"]), 2)

    def test_resume_missing_worker_stops_without_relaunch(self):
        plan = self.write_plan([self.step("S1")])
        raw = plan.read_bytes()
        state = self.dir / "state.json"
        state.write_text(json.dumps({
            "run_id": "r1", "plan_sha256": hashlib.sha256(raw).hexdigest(),
            "verify_baseline": {}, "snapshots": {"S1": {"git": True, "head": "h0", "files": {}}},
            "notified": False, "notify_error": "", "finished": False, "stop_reason": "",
            "steps": {"S1": {
                "status": "launching", "agent_id": "",
                "labels": {"orche_run": "r1", "orche_step": "S1"},
                "changed": [], "tests_changed": [], "check_rc": None,
                "verify_rc": None, "review_status": "", "review_agent_id": "",
                "fix_agent_id": "", "archived": False, "error": "",
            }},
        }), encoding="utf-8")
        fake = FakePaseo(ls_items=[])
        with mock.patch.object(oh, "run_paseo", side_effect=fake), \
                mock.patch.object(oh, "snapshot", return_value={"git": True, "head": "h0", "files": {}}), \
                contextlib.redirect_stdout(io.StringIO()):
            run = oh.Run(plan, state, "r1")
            rc = run.execute()
        self.assertEqual(rc, 1)
        self.assertEqual([c for c in fake.calls if c[0] == "run"], [])
        saved = json.loads(state.read_text(encoding="utf-8"))
        self.assertIn("refusing to relaunch", saved["steps"]["S1"]["error"])

    def test_resume_recovers_labeled_worker(self):
        plan = self.write_plan([self.step("S1")])
        raw = plan.read_bytes()
        state = self.dir / "state.json"
        state.write_text(json.dumps({
            "run_id": "r1", "plan_sha256": hashlib.sha256(raw).hexdigest(),
            "verify_baseline": {}, "snapshots": {"S1": {"git": True, "head": "h0", "files": {}}},
            "notified": False, "notify_error": "", "finished": False, "stop_reason": "",
            "steps": {"S1": {
                "status": "launching", "agent_id": "",
                "labels": {"orche_run": "r1", "orche_step": "S1"},
                "changed": [], "tests_changed": [], "check_rc": None,
                "verify_rc": None, "review_status": "", "review_agent_id": "",
                "fix_agent_id": "", "archived": False, "error": "",
            }},
        }), encoding="utf-8")
        fake = FakePaseo(ls_items=[{
            "id": "recovered-1",
            "labels": {"orche_run": "r1", "orche_step": "S1"},
            "status": "idle",
        }])
        fake.agents["recovered-1"] = "S1"
        with mock.patch.object(oh, "run_paseo", side_effect=fake), \
                mock.patch.object(oh, "snapshot", return_value={"git": True, "head": "h0", "files": {}}), \
                mock.patch.object(oh, "check_files", return_value=([], 0, "")), \
                contextlib.redirect_stdout(io.StringIO()):
            run = oh.Run(plan, state, "r1")
            rc = run.execute()
        self.assertEqual(rc, 0)
        self.assertEqual([c for c in fake.calls if c[0] == "run"], [])
        saved = json.loads(state.read_text(encoding="utf-8"))
        self.assertEqual(saved["steps"]["S1"]["status"], "DONE")
        self.assertEqual(saved["steps"]["S1"]["agent_id"], "recovered-1")

    def test_completion_notify_once_and_failure_recorded(self):
        fake = FakePaseo()
        run, state = self.make_run(
            [self.step("S1")], fake, check_changes=[(["src/a.py"], 0, "")])
        with contextlib.redirect_stdout(io.StringIO()):
            rc = run.execute(notify_agent="coord")
        self.assertEqual(rc, 0)
        sends = [c for c in fake.calls if c[0] == "send"]
        self.assertEqual(len(sends), 1)
        self.assertEqual(sends[0][1], "--no-wait")
        self.assertEqual(sends[0][2], "coord")
        saved = json.loads(state.read_text(encoding="utf-8"))
        self.assertTrue(saved["notified"])

        fake2 = FakePaseo(send_fail=True)
        run2, state2 = self.make_run(
            [self.step("S1")], fake2, check_changes=[(["src/a.py"], 0, "")],
            state_name="state2.json")
        with contextlib.redirect_stdout(io.StringIO()), \
                contextlib.redirect_stderr(io.StringIO()):
            rc2 = run2.execute(notify_agent="coord")
        self.assertEqual(rc2, 0)
        saved2 = json.loads(state2.read_text(encoding="utf-8"))
        self.assertIn("notify failed", saved2["notify_error"])

    def test_require_change_default_and_zero_change_fails(self):
        fake = FakePaseo()
        run, state = self.make_run(
            [self.step("S1", allow=["src/a.py"]),
             self.step("S2", allow=[]),
             self.step("S3", allow=["src/b.py"], require_change=False)],
            fake,
            check_changes=[
                (["src/a.py"], 0, ""), (["src/a.py"], 0, ""),
                ([], 0, ""), ([], 0, ""),
                ([], 0, ""), ([], 0, ""),
            ],
        )
        with contextlib.redirect_stdout(io.StringIO()):
            rc = run.execute()
        self.assertEqual(rc, 0)
        self.assertEqual(
            [call[3] for call in run._test_check_calls],
            [True, True, False, False, False, False])

        fake2 = FakePaseo()
        run2, state2 = self.make_run(
            [self.step("S1", allow=["src/a.py"])], fake2,
            check_changes=[([], 4, "NO_ALLOWED_CHANGE")],
            state_name="state2.json")
        with contextlib.redirect_stdout(io.StringIO()):
            rc2 = run2.execute()
        self.assertEqual(rc2, 1)
        saved = json.loads(state2.read_text(encoding="utf-8"))
        self.assertIn("NO_ALLOWED_CHANGE", saved["steps"]["S1"]["error"])

    def test_post_verify_file_check_catches_tamper(self):
        fake = FakePaseo()
        run, state = self.make_run(
            [self.step("S1", verify_cmd="echo ok")], fake,
            verify_codes=[0, 0],
            check_changes=[
                (["src/a.py"], 0, ""),
                (["src/a.py", "rogue.py"], 3, "UNEXPECTED: rogue.py"),
            ],
        )
        with contextlib.redirect_stdout(io.StringIO()):
            rc = run.execute()
        self.assertEqual(rc, 1)
        saved = json.loads(state.read_text(encoding="utf-8"))
        self.assertIn("rogue.py", saved["steps"]["S1"]["error"])
        self.assertEqual(len(run._test_check_calls), 2)

    def test_post_review_file_check_catches_tamper_and_keeps_tests_flag(self):
        fake = FakePaseo()
        run, state = self.make_run(
            [self.step("S1", verify_cmd="echo ok", review=True,
                       review_provider="r/m")], fake,
            verify_codes=[0, 0],
            check_changes=[
                (["src/a.py"], 0, ""),
                (["src/a.py", "tests/test_x.py"], 0, ""),
                (["src/a.py", "secret.py"], 3, "UNEXPECTED: secret.py"),
            ],
        )
        with contextlib.redirect_stdout(io.StringIO()):
            rc = run.execute()
        self.assertEqual(rc, 1)
        saved = json.loads(state.read_text(encoding="utf-8"))
        self.assertEqual(saved["steps"]["S1"]["tests_changed"], ["tests/test_x.py"])
        self.assertIn("secret.py", saved["steps"]["S1"]["error"])
        self.assertEqual(len(run._test_check_calls), 3)

    def test_worker_error_statuses_fail_immediately(self):
        for index, wait_status in enumerate(["error", "failed", "closed"]):
            fake = FakePaseo()
            fake.wait_status = wait_status
            run, state = self.make_run(
                [self.step("S1")], fake, state_name=f"state-{index}.json")
            with contextlib.redirect_stdout(io.StringIO()):
                rc = run.execute()
            self.assertEqual(rc, 1)
            saved = json.loads(state.read_text(encoding="utf-8"))
            self.assertEqual(saved["steps"]["S1"]["status"], "FAILED")
            self.assertIn(f"worker status: {wait_status}",
                          saved["steps"]["S1"]["error"])

    def test_review_resume_missing_worker_stops_without_relaunch(self):
        plan = self.write_plan([self.step("S1", review=True, review_provider="r/m")])
        row = self.row(
            status="RUNNING", phase="review", agent_id="impl-1",
            labels={"orche_run": "r1", "orche_step": "S1-rev1"},
            changed=["src/a.py"], check_rc=0)
        state = self.make_state(plan, "r1", {"S1": row}, snapshots={
            "S1": {"git": True, "head": "h0", "files": {}}})
        fake = FakePaseo(ls_items=[])
        with mock.patch.object(oh, "run_paseo", side_effect=fake), \
                mock.patch.object(oh, "snapshot", return_value={"git": True, "head": "h0", "files": {}}), \
                contextlib.redirect_stdout(io.StringIO()):
            run = oh.Run(plan, state, "r1")
            rc = run.execute()
        self.assertEqual(rc, 1)
        self.assertEqual([c for c in fake.calls if c[0] == "run"], [])
        saved = json.loads(state.read_text(encoding="utf-8"))
        self.assertIn("refusing to relaunch", saved["steps"]["S1"]["error"])

    def test_review_resume_recovers_labeled_worker(self):
        plan = self.write_plan([self.step("S1", review=True, review_provider="r/m")])
        row = self.row(
            status="RUNNING", phase="review", agent_id="impl-1",
            labels={"orche_run": "r1", "orche_step": "S1-rev1"},
            changed=["src/a.py"], check_rc=0)
        state = self.make_state(plan, "r1", {"S1": row}, snapshots={
            "S1": {"git": True, "head": "h0", "files": {}}})
        fake = FakePaseo(ls_items=[{
            "id": "rev-agent",
            "labels": {"orche_run": "r1", "orche_step": "S1-rev1"},
            "status": "idle",
        }])
        fake.agents["rev-agent"] = "S1-rev1"
        with mock.patch.object(oh, "run_paseo", side_effect=fake), \
                mock.patch.object(oh, "snapshot", return_value={"git": True, "head": "h0", "files": {}}), \
                mock.patch.object(oh, "check_files", return_value=(["src/a.py"], 0, "")), \
                contextlib.redirect_stdout(io.StringIO()):
            run = oh.Run(plan, state, "r1")
            rc = run.execute()
        self.assertEqual(rc, 0)
        self.assertEqual([c for c in fake.calls if c[0] == "run"], [])
        saved = json.loads(state.read_text(encoding="utf-8"))
        self.assertEqual(saved["steps"]["S1"]["status"], "DONE")
        self.assertEqual(saved["steps"]["S1"]["review_status"], "pass")
        self.assertTrue(saved["steps"]["S1"]["review_done"])

    def test_fix_resume_missing_worker_stops_without_relaunch(self):
        plan = self.write_plan([self.step("S1", review=True, review_provider="r/m")])
        row = self.row(
            status="RUNNING", phase="fix", agent_id="impl-1",
            labels={"orche_run": "r1", "orche_step": "S1-fix1"},
            changed=["src/a.py"], check_rc=0,
            review_status="needs-fix", review_done=True,
            review_reply="ID: S1-rev1\nStatus: needs-fix\nFindings: bug")
        state = self.make_state(plan, "r1", {"S1": row}, snapshots={
            "S1": {"git": True, "head": "h0", "files": {}}},
            fix_snapshots={"S1": {"git": True, "head": "fix0", "files": {}}})
        fake = FakePaseo(ls_items=[])
        with mock.patch.object(oh, "run_paseo", side_effect=fake), \
                mock.patch.object(oh, "snapshot", return_value={"git": True, "head": "h0", "files": {}}), \
                contextlib.redirect_stdout(io.StringIO()):
            run = oh.Run(plan, state, "r1")
            rc = run.execute()
        self.assertEqual(rc, 1)
        self.assertEqual([c for c in fake.calls if c[0] == "run"], [])
        saved = json.loads(state.read_text(encoding="utf-8"))
        self.assertIn("refusing to relaunch", saved["steps"]["S1"]["error"])

    def test_fix_resume_recovers_labeled_worker(self):
        plan = self.write_plan([self.step("S1", review=True, review_provider="r/m")])
        row = self.row(
            status="RUNNING", phase="fix", agent_id="impl-1",
            labels={"orche_run": "r1", "orche_step": "S1-fix1"},
            changed=["src/a.py"], check_rc=0,
            review_status="needs-fix", review_done=True,
            review_reply="ID: S1-rev1\nStatus: needs-fix\nFindings: bug")
        state = self.make_state(plan, "r1", {"S1": row}, snapshots={
            "S1": {"git": True, "head": "h0", "files": {}}},
            fix_snapshots={"S1": {"git": True, "head": "fix0", "files": {}}})
        fake = FakePaseo(ls_items=[{
            "id": "fix-agent",
            "labels": {"orche_run": "r1", "orche_step": "S1-fix1"},
            "status": "idle",
        }])
        fake.agents["fix-agent"] = "S1-fix1"
        with mock.patch.object(oh, "run_paseo", side_effect=fake), \
                mock.patch.object(oh, "snapshot", return_value={"git": True, "head": "h0", "files": {}}), \
                mock.patch.object(oh, "check_files", return_value=(["src/a.py"], 0, "")), \
                contextlib.redirect_stdout(io.StringIO()):
            run = oh.Run(plan, state, "r1")
            rc = run.execute()
        self.assertEqual(rc, 0)
        self.assertEqual([c for c in fake.calls if c[0] == "run"], [])
        saved = json.loads(state.read_text(encoding="utf-8"))
        self.assertEqual(saved["steps"]["S1"]["status"], "DONE")
        self.assertTrue(saved["steps"]["S1"]["fix_done"])

    def test_timeout_resume_completion_notifies(self):
        fake = FakePaseo()
        fake.wait_status = "timeout"
        run, state = self.make_run(
            [self.step("S1")], fake,
            check_changes=[(["src/a.py"], 0, ""), (["src/a.py"], 0, "")])
        with contextlib.redirect_stdout(io.StringIO()):
            rc1 = run.execute(notify_agent="coord")
        self.assertEqual(rc1, 124)
        self.assertEqual(len([c for c in fake.calls if c[0] == "send"]), 1)
        saved = json.loads(state.read_text(encoding="utf-8"))
        self.assertEqual(saved["stop_reason"], "timeout")
        self.assertTrue(saved["notified"])
        fake.wait_status = "idle"
        run2 = oh.Run(self.write_plan([self.step("S1")], name="plan.json"), state)
        with contextlib.redirect_stdout(io.StringIO()):
            rc2 = run2.execute(notify_agent="coord")
        self.assertEqual(rc2, 0)
        sends = [c for c in fake.calls if c[0] == "send"]
        self.assertEqual(len(sends), 2)
        self.assertIn("completed", sends[1][-1])
        saved = json.loads(state.read_text(encoding="utf-8"))
        self.assertEqual(saved["stop_reason"], "completed")

    def test_verify_receives_step_timeout(self):
        fake = FakePaseo()
        run, state = self.make_run(
            [self.step("S1", verify_cmd="echo ok", timeout=9)], fake,
            check_changes=[(["src/a.py"], 0, ""), (["src/a.py"], 0, "")])
        with contextlib.redirect_stdout(io.StringIO()):
            rc = run.execute()
        self.assertEqual(rc, 0)
        self.assertEqual(len(run._test_subprocess_calls), 2)
        self.assertTrue(all(
            call[1]["timeout"] == 9 for call in run._test_subprocess_calls))

    def test_fix_zero_change_fails_against_fix_snapshot(self):
        fake = FakePaseo(replies={
            "S1-rev1": "ID: S1-rev1\nStatus: needs-fix\nFindings: bug",
        })

        def check_handler(args):
            if args[0].get("head") == "fix":
                return ([], 4, "NO_ALLOWED_CHANGE")
            return (["src/a.py"], 0, "")

        run, state = self.make_run(
            [self.step("S1", review=True, review_provider="r/m")], fake,
            snapshot_values=[
                {"git": True, "head": "impl", "files": {}},
                {"git": True, "head": "fix", "files": {}},
            ],
            check_handler=check_handler,
        )
        with contextlib.redirect_stdout(io.StringIO()):
            rc = run.execute()
        self.assertEqual(rc, 1)
        saved = json.loads(state.read_text(encoding="utf-8"))
        self.assertEqual(saved["fix_snapshots"]["S1"]["head"], "fix")
        self.assertEqual(saved["steps"]["S1"]["status"], "FAILED")
        self.assertIn("NO_ALLOWED_CHANGE", saved["steps"]["S1"]["error"])

    def test_verify_timeout_returns_124_and_allows_resume(self):
        fake = FakePaseo()
        run, state = self.make_run(
            [self.step("S1", verify_cmd="echo ok")], fake,
            verify_codes=[0, 124],
            check_changes=[
                (["src/a.py"], 0, ""), (["src/a.py"], 0, ""),
                (["src/a.py"], 0, ""),
            ],
        )
        with contextlib.redirect_stdout(io.StringIO()):
            rc1 = run.execute()
        self.assertEqual(rc1, 124)
        saved = json.loads(state.read_text(encoding="utf-8"))
        self.assertEqual(saved["stop_reason"], "timeout")
        self.assertEqual(saved["steps"]["S1"]["status"], "RUNNING")
        self.assertIn("verify_cmd failed (rc 124)", saved["steps"]["S1"]["error"])
        run._test_verify_codes.append(0)
        run2 = oh.Run(self.write_plan([self.step("S1", verify_cmd="echo ok")], name="plan.json"), state)
        with contextlib.redirect_stdout(io.StringIO()):
            rc2 = run2.execute()
        self.assertEqual(rc2, 0)
        saved = json.loads(state.read_text(encoding="utf-8"))
        self.assertEqual(saved["steps"]["S1"]["status"], "DONE")

    def test_paseo_system_exit_marks_failed_and_notifies(self):
        class FailingLogsPaseo(FakePaseo):
            def __call__(self, *args, expect_json=True):
                if args and args[0] == "logs":
                    self.calls.append(args)
                    raise SystemExit(7)
                return super().__call__(*args, expect_json=expect_json)

        fake = FailingLogsPaseo()
        run, state = self.make_run([self.step("S1")], fake)
        with contextlib.redirect_stdout(io.StringIO()):
            rc = run.execute(notify_agent="coord")
        self.assertEqual(rc, 7)
        saved = json.loads(state.read_text(encoding="utf-8"))
        self.assertEqual(saved["steps"]["S1"]["status"], "FAILED")
        self.assertIn("paseo call failed (exit 7)", saved["steps"]["S1"]["error"])
        self.assertEqual(saved["stop_reason"], "failed")
        sends = [c for c in fake.calls if c[0] == "send"]
        self.assertEqual(len(sends), 1)


class VerifyTest(HelperTestBase):
    def test_timeout_returns_124(self):
        with mock.patch.object(
                oh.subprocess, "run",
                side_effect=oh.subprocess.TimeoutExpired("cmd", 5)):
            rc, out = oh.run_verify(["python3", "-c", "pass"], self.dir, timeout=5)
        self.assertEqual(rc, 124)
        self.assertIn("timeout", out)

    def test_list_cmd_resolves_which_and_passes_timeout(self):
        captured = {}

        def fake_run(cmd, **kwargs):
            captured["cmd"] = cmd
            captured["kwargs"] = kwargs
            return FakeProc(0, "ok", "")

        with mock.patch.object(oh.subprocess, "run", side_effect=fake_run), \
                mock.patch.object(oh.shutil, "which", return_value="/resolved/python3"):
            rc, out = oh.run_verify(["python3", "script.py"], self.dir, timeout=7)
        self.assertEqual(rc, 0)
        self.assertEqual(captured["cmd"], ["/resolved/python3", "script.py"])
        self.assertEqual(captured["kwargs"]["timeout"], 7)
        self.assertFalse(captured["kwargs"]["shell"])


if __name__ == "__main__":
    unittest.main()
