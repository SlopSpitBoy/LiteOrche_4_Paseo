import contextlib
import hashlib
import io
import json
import subprocess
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
        self.agent_runs = {}
        self.archived = set()
        self.replies = dict(replies or {})
        self.ls_items = list(ls_items or [])
        self.send_fail = send_fail
        self.counter = 0
        self.wait_status = "idle"
        self.pending_steps = set()
        self.error_message = ""
        self.status_after_send = None
        self.status_by_step = {}
        self.after_send_status_by_step = {}

    @staticmethod
    def _labels(args):
        return [
            args[i + 1] for i, item in enumerate(args)
            if item == "--label" and i + 1 < len(args)
        ]

    def agent_status(self, aid):
        step = self.agents.get(aid)
        if step in self.status_by_step:
            return self.status_by_step[step]
        for item in self.ls_items:
            if item.get("id") == aid and item.get("status"):
                return item["status"]
        return self.wait_status

    def __call__(self, *args, expect_json=True):
        self.calls.append(args)
        cmd = args[0]
        if cmd == "run":
            labels = self._labels(args)
            step = next(
                (label.split("=", 1)[1] for label in labels
                 if label.startswith("orche_step=")), "unknown")
            run_id = next(
                (label.split("=", 1)[1] for label in labels
                 if label.startswith("orche_run=")), "r1")
            self.counter += 1
            aid = f"agent-{step}-{self.counter}"
            self.agents[aid] = step
            self.agent_runs[aid] = run_id
            return aid
        if cmd == "wait":
            return {"status": self.wait_status}
        if cmd == "inspect":
            aid = args[-1]
            pending = ["permission"] if self.agents.get(aid) in self.pending_steps else []
            return {"Status": self.agent_status(aid), "PendingPermissions": pending}
        if cmd == "logs":
            aid = args[-1]
            step = self.agents.get(aid, "unknown")
            reply = self.replies.get(step)
            if reply is None:
                if step.endswith(("-rev1", "-rev2")):
                    reply = f"ID: {step}\nStatus: pass\nFindings: none"
                else:
                    reply = (
                        f"ID: {step}\nStatus: done\nChanged: x\n"
                        "Verification: pass\nChecks: ok\nNotes: none"
                    )
            items = [{"type": "user_message", "text": "q"}]
            if self.error_message and self.agent_status(aid) in ("error", "closed"):
                items.append({"type": "error", "message": self.error_message})
            items.append({"type": "assistant_message", "text": reply})
            return {"items": items}
        if cmd == "archive":
            if len(args) > 1:
                self.archived.add(args[1])
            return ""
        if cmd == "send":
            if self.send_fail:
                raise SystemExit(1)
            aid = args[2] if len(args) > 2 else ""
            step = self.agents.get(aid)
            if aid in self.agents and len(args) > 3:
                msg = args[-1]
                m = oh.re.search(r"\[STEP_ID:\s*([^\]]+)\]", msg)
                if m:
                    self.agents[aid] = m.group(1).strip()
            if step in self.after_send_status_by_step:
                self.status_by_step[step] = self.after_send_status_by_step[step]
            elif self.status_after_send is not None:
                self.wait_status = self.status_after_send
            return ""
        if cmd == "ls":
            items = [dict(item) for item in self.ls_items if item.get("id") not in self.archived]
            ids = {item.get("id") for item in items}
            for aid, step in self.agents.items():
                if aid in ids or aid in self.archived:
                    continue
                items.append({
                    "id": aid,
                    "labels": {"orche_run": self.agent_runs.get(aid, "r1"), "orche_step": step},
                    "status": self.agent_status(aid),
                })
            return items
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

    def test_non_utf8_after_guard_exits_2(self):
        path = self.dir / "bad.txt"
        path.write_bytes(b"a" * 9000 + b"\xff")
        err = io.StringIO()
        with contextlib.redirect_stderr(err), self.assertRaises(SystemExit) as ctx:
            oh.cmd_peek(oh.argparse.Namespace(file=str(path), start=1, lines=200))
        self.assertEqual(ctx.exception.code, 2)
        self.assertIn("binary or non-UTF-8 file", err.getvalue())

    def test_start_beyond_eof_is_empty(self):
        path = self.dir / "short.txt"
        path.write_text("a\nb\n", encoding="utf-8")
        out, _ = self.run_peek(oh.argparse.Namespace(file=str(path), start=10, lines=5))
        self.assertEqual(out, "")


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
            verify_codes=[0, 0],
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
        self.assertNotIn("verify_baseline", saved)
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
            check_handler=lambda args: ([], 0, "") if not args[1] else (["src/a.py"], 0, ""),
        )
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            rc = run.execute()
        self.assertEqual(rc, 0)
        saved = json.loads(state.read_text(encoding="utf-8"))
        self.assertEqual(saved["steps"]["S1"]["status"], "DONE")
        self.assertEqual(saved["steps"]["S1"]["review_status"], "pass")
        self.assertTrue(saved["steps"]["S1"]["rereview_done"])
        self.assertEqual(
            saved["steps"]["S1"]["rereview_agent_id"],
            saved["steps"]["S1"]["review_agent_id"],
        )
        launched = []
        for call in fake.calls:
            if call[0] == "run":
                labels = FakePaseo._labels(call)
                step = next(l.split("=", 1)[1] for l in labels if l.startswith("orche_step="))
                launched.append((step, call[call.index("--") + 1]))
        self.assertEqual([s for s, _ in launched], ["S1", "S1-rev1", "S1-fix1"])
        sends = [c for c in fake.calls if c[0] == "send"]
        self.assertEqual(len(sends), 1)
        self.assertEqual(sends[0][2], saved["steps"]["S1"]["review_agent_id"])
        self.assertIn("[STEP_ID: S1-rev2]", sends[0][-1])
        self.assertIn("Fix-changed files (inspect first): src/a.py", sends[0][-1])
        self.assertIn("new regressions", sends[0][-1])
        self.assertIn(saved["steps"]["S1"]["review_agent_id"], fake.archived)
        self.assertIn("REVIEW: pass (after fix, reused)", out.getvalue())
        fix_brief = launched[2][1]
        self.assertIn("bug at src/a.py:1", fix_brief)
        self.assertIn("Implement S1", fix_brief)
        self.assertEqual(saved["steps"]["S1"]["verify_rc"], 0)

    def test_rereview_still_needs_fix_fails(self):
        fake = FakePaseo(replies={
            "S1-rev1": "ID: S1-rev1\nStatus: needs-fix\nFindings: bug at src/a.py:1",
            "S1-rev2": "ID: S1-rev2\nStatus: needs-fix\nFindings: still broken",
        })
        run, state = self.make_run(
            [self.step("S1", review=True, review_provider="r/model")],
            fake,
            check_changes=[(["src/a.py"], 0, "")],
        )
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            rc = run.execute()
        self.assertEqual(rc, 1)
        saved = json.loads(state.read_text(encoding="utf-8"))
        self.assertEqual(saved["steps"]["S1"]["status"], "FAILED")
        self.assertEqual(saved["steps"]["S1"]["review_status"], "needs-fix")
        self.assertIn("re-review still needs-fix", saved["steps"]["S1"]["error"])
        self.assertIn("Findings: still broken", out.getvalue())
        self.assertIn(saved["steps"]["S1"]["review_agent_id"], fake.archived)

    def test_rereview_falls_back_to_fresh_worker_when_reviewer_gone(self):
        plan = self.write_plan([self.step("S1", review=True, review_provider="r/m")])
        row = self.row(
            status="RUNNING", phase="fix", agent_id="impl-1",
            labels={"orche_run": "r1", "orche_step": "S1-fix1"},
            changed=["src/a.py"], check_rc=0,
            review_status="needs-fix", review_done=True,
            review_agent_id="gone-rev",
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
        run_calls = [c for c in fake.calls if c[0] == "run"]
        self.assertEqual(len(run_calls), 1)
        self.assertIn("orche_step=S1-rev2", FakePaseo._labels(run_calls[0]))
        self.assertIn("Original brief:", run_calls[0][-1])
        self.assertIn("Previous review findings", run_calls[0][-1])
        self.assertIn("Findings: bug", run_calls[0][-1])
        saved = json.loads(state.read_text(encoding="utf-8"))
        self.assertEqual(saved["steps"]["S1"]["status"], "DONE")
        self.assertEqual(saved["steps"]["S1"]["review_status"], "pass")

    def test_rereview_waits_past_stale_first_review_reply(self):
        rev1_reply = "ID: S1-rev1\nStatus: needs-fix\nFindings: bug at src/a.py:1"
        rev2_reply = "ID: S1-rev2\nStatus: pass\nFindings: none"
        fake = FakePaseo(replies={"S1-rev1": rev1_reply, "S1-rev2": rev2_reply})
        run, state = self.make_run(
            [self.step("S1", review=True, review_provider="r/model")],
            fake,
            check_changes=[(["src/a.py"], 0, "")],
        )
        orig_extract = oh.extract_reply
        stale = {"returned": False}

        def flaky_extract(agent_id, tail):
            reply = orig_extract(agent_id, tail)
            if reply == rev2_reply and not stale["returned"]:
                stale["returned"] = True
                return rev1_reply
            return reply

        sleeps = []
        with mock.patch.object(oh, "extract_reply", side_effect=flaky_extract), \
                mock.patch.object(oh.time, "sleep", side_effect=sleeps.append), \
                contextlib.redirect_stdout(io.StringIO()):
            rc = run.execute()
        self.assertEqual(rc, 0)
        self.assertEqual(sleeps, [1])
        saved = json.loads(state.read_text(encoding="utf-8"))
        self.assertEqual(saved["steps"]["S1"]["status"], "DONE")
        self.assertEqual(saved["steps"]["S1"]["review_status"], "pass")

    def test_fix_verify_failure_stops_immediately(self):
        fake = FakePaseo(replies={
            "S1-rev1": "ID: S1-rev1\nStatus: needs-fix\nFindings: bug",
        })
        run, state = self.make_run(
            [self.step("S1", verify_cmd="echo ok", review=True,
                       review_provider="r/model")],
            fake,
            verify_codes=[0, 1],
            check_changes=[(["src/a.py"], 0, ""), (["src/a.py"], 0, "")],
        )
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            rc = run.execute()
        self.assertEqual(rc, 1)
        saved = json.loads(state.read_text(encoding="utf-8"))
        self.assertEqual(saved["steps"]["S1"]["status"], "FAILED")
        self.assertIn("verify_cmd failed", saved["steps"]["S1"]["error"])
        self.assertIn(saved["steps"]["S1"]["review_agent_id"], fake.archived)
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
            verify_codes=[0],
            snapshot_values=[
                {"git": True, "head": "h0", "files": {}},
                {"git": True, "head": "h0", "files": {"src/a.py": "rev"}},
            ],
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
        self.assertEqual(saved["steps"]["S1"]["changed"], ["src/a.py", "tests/test_x.py"])
        self.assertIn("review file check failed", saved["steps"]["S1"]["error"])
        self.assertIn("secret.py", saved["steps"]["S1"]["error"])
        self.assertEqual(len(run._test_check_calls), 3)
        review_call = run._test_check_calls[2]
        self.assertEqual(review_call[0]["files"], {"src/a.py": "rev"})
        self.assertEqual(review_call[1], [])
        self.assertFalse(review_call[3])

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
            review_agent_id="rev-agent",
            review_reply="ID: S1-rev1\nStatus: needs-fix\nFindings: bug")
        state = self.make_state(plan, "r1", {"S1": row}, snapshots={
            "S1": {"git": True, "head": "h0", "files": {}}},
            fix_snapshots={"S1": {"git": True, "head": "fix0", "files": {}}})
        fake = FakePaseo(ls_items=[
            {
                "id": "fix-agent",
                "labels": {"orche_run": "r1", "orche_step": "S1-fix1"},
                "status": "idle",
            },
            {
                "id": "rev-agent",
                "labels": {"orche_run": "r1", "orche_step": "S1-rev1"},
                "status": "idle",
            },
        ])
        fake.agents["fix-agent"] = "S1-fix1"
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
        self.assertTrue(saved["steps"]["S1"]["fix_done"])

    def test_timeout_resume_completion_notifies(self):
        fake = FakePaseo()
        fake.wait_status = "running"
        run, state = self.make_run(
            [self.step("S1", timeout=5)], fake,
            check_changes=[(["src/a.py"], 0, ""), (["src/a.py"], 0, "")])
        clock = {"t": 0.0}

        def fake_monotonic():
            return clock["t"]

        def fake_sleep(sec):
            clock["t"] += sec

        with mock.patch.object(oh.time, "monotonic", side_effect=fake_monotonic), \
                mock.patch.object(oh.time, "sleep", side_effect=fake_sleep), \
                contextlib.redirect_stdout(io.StringIO()):
            rc1 = run.execute(notify_agent="coord")
        self.assertEqual(rc1, 124)
        self.assertEqual(len([c for c in fake.calls if c[0] == "send"]), 1)
        saved = json.loads(state.read_text(encoding="utf-8"))
        self.assertEqual(saved["stop_reason"], "timeout")
        self.assertTrue(saved["notified"])
        fake.wait_status = "idle"
        run2 = oh.Run(self.write_plan(
            [self.step("S1", timeout=5)], name="plan.json"), state)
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
        self.assertEqual(len(run._test_subprocess_calls), 1)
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
                {"git": True, "head": "review", "files": {}},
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
            verify_codes=[124],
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

    def test_review_snapshot_saved_and_readonly_check(self):
        fake = FakePaseo()
        run, state = self.make_run(
            [self.step("S1", review=True, review_provider="r/m")], fake,
            snapshot_values=[
                {"git": True, "head": "impl0", "files": {}},
                {"git": True, "head": "rev0", "files": {"src/a.py": "x"}},
            ],
            check_changes=[(["src/a.py"], 0, ""), (["src/a.py"], 0, "")],
        )
        with contextlib.redirect_stdout(io.StringIO()):
            rc = run.execute()
        self.assertEqual(rc, 0)
        saved = json.loads(state.read_text(encoding="utf-8"))
        self.assertEqual(saved["review_snapshots"]["S1"]["head"], "rev0")
        review_calls = [c for c in run._test_check_calls if c[1] == []]
        self.assertEqual(len(review_calls), 1)
        self.assertEqual(review_calls[0][0]["head"], "rev0")
        self.assertFalse(review_calls[0][3])

    def test_pending_permissions_fails_immediately(self):
        fake = FakePaseo()
        fake.pending_steps = {"S1"}
        run, state = self.make_run([self.step("S1")], fake)
        with contextlib.redirect_stdout(io.StringIO()):
            rc = run.execute()
        self.assertEqual(rc, 1)
        saved = json.loads(state.read_text(encoding="utf-8"))
        self.assertIn("S1 NEEDS_INPUT: pending permissions", saved["steps"]["S1"]["error"])
        self.assertFalse(any(c[0] == "wait" for c in fake.calls))

    def test_pending_permissions_impl_resumes_same_worker(self):
        fake = FakePaseo()
        fake.pending_steps = {"S1"}
        run, state = self.make_run(
            [self.step("S1")], fake,
            check_changes=[(["src/a.py"], 0, "")])
        with contextlib.redirect_stdout(io.StringIO()):
            rc1 = run.execute(notify_agent="coord")
        self.assertEqual(rc1, 1)
        saved = json.loads(state.read_text(encoding="utf-8"))
        self.assertEqual(saved["steps"]["S1"]["status"], "NEEDS_INPUT")
        self.assertEqual(saved["stop_reason"], "needs_input")
        self.assertEqual(saved["steps"]["S1"]["error"],
                         "S1 NEEDS_INPUT: pending permissions")
        self.assertTrue(saved["notified"])
        agent_id = saved["steps"]["S1"]["agent_id"]
        self.assertTrue(agent_id)
        runs_before = len([c for c in fake.calls if c[0] == "run"])

        fake.pending_steps.clear()
        run2 = oh.Run(run.plan_path, state)
        with contextlib.redirect_stdout(io.StringIO()):
            rc2 = run2.execute(notify_agent="coord")
        self.assertEqual(rc2, 0)
        saved2 = json.loads(state.read_text(encoding="utf-8"))
        self.assertEqual(saved2["steps"]["S1"]["status"], "DONE")
        self.assertEqual(saved2["steps"]["S1"]["agent_id"], agent_id)
        self.assertEqual(saved2["stop_reason"], "completed")
        self.assertTrue(saved2["notified"])
        self.assertEqual(len([c for c in fake.calls if c[0] == "run"]), runs_before)
        coord_sends = [
            c for c in fake.calls
            if c[0] == "send" and len(c) > 2 and c[2] == "coord"
        ]
        self.assertEqual(len(coord_sends), 2)

    def test_pending_permissions_review_resumes_same_worker(self):
        fake = FakePaseo()
        fake.pending_steps = {"S1-rev1"}
        run, state = self.make_run(
            [self.step("S1", review=True, review_provider="r/model")],
            fake,
            check_changes=[(["src/a.py"], 0, "")])
        with contextlib.redirect_stdout(io.StringIO()):
            rc1 = run.execute()
        self.assertEqual(rc1, 1)
        saved = json.loads(state.read_text(encoding="utf-8"))
        self.assertEqual(saved["steps"]["S1"]["status"], "NEEDS_INPUT")
        self.assertEqual(saved["stop_reason"], "needs_input")
        self.assertEqual(saved["steps"]["S1"]["phase"], "review")
        review_agent = saved["steps"]["S1"]["review_agent_id"]
        self.assertTrue(review_agent)
        runs_before = len([c for c in fake.calls if c[0] == "run"])

        fake.pending_steps.clear()
        run2 = oh.Run(run.plan_path, state)
        with contextlib.redirect_stdout(io.StringIO()):
            rc2 = run2.execute()
        self.assertEqual(rc2, 0)
        saved2 = json.loads(state.read_text(encoding="utf-8"))
        self.assertEqual(saved2["steps"]["S1"]["status"], "DONE")
        self.assertEqual(saved2["steps"]["S1"]["review_agent_id"], review_agent)
        self.assertEqual(len([c for c in fake.calls if c[0] == "run"]), runs_before)

    def test_pending_permissions_fix_resumes_same_worker(self):
        fake = FakePaseo(replies={
            "S1-rev1": "ID: S1-rev1\nStatus: needs-fix\nFindings: bug at src/a.py:1",
        })
        fake.pending_steps = {"S1-fix1"}
        run, state = self.make_run(
            [self.step("S1", review=True, review_provider="r/model")],
            fake,
            check_changes=[(["src/a.py"], 0, "")])
        with contextlib.redirect_stdout(io.StringIO()):
            rc1 = run.execute()
        self.assertEqual(rc1, 1)
        saved = json.loads(state.read_text(encoding="utf-8"))
        self.assertEqual(saved["steps"]["S1"]["status"], "NEEDS_INPUT")
        self.assertEqual(saved["stop_reason"], "needs_input")
        self.assertEqual(saved["steps"]["S1"]["phase"], "fix")
        fix_agent = saved["steps"]["S1"]["fix_agent_id"]
        self.assertTrue(fix_agent)
        runs_before = len([c for c in fake.calls if c[0] == "run"])

        fake.pending_steps.clear()
        run2 = oh.Run(run.plan_path, state)
        with contextlib.redirect_stdout(io.StringIO()):
            rc2 = run2.execute()
        self.assertEqual(rc2, 0)
        saved2 = json.loads(state.read_text(encoding="utf-8"))
        self.assertEqual(saved2["steps"]["S1"]["status"], "DONE")
        self.assertEqual(saved2["steps"]["S1"]["fix_agent_id"], fix_agent)
        self.assertEqual(len([c for c in fake.calls if c[0] == "run"]), runs_before)

    def test_network_error_retries_and_recovers(self):
        fake = FakePaseo()
        fake.wait_status = "error"
        fake.error_message = "network timeout"
        fake.status_after_send = "idle"
        run, state = self.make_run(
            [self.step("S1")], fake,
            check_changes=[(["src/a.py"], 0, ""), (["src/a.py"], 0, "")])
        sleeps = []
        with mock.patch.object(oh.time, "sleep", side_effect=sleeps.append), \
                contextlib.redirect_stdout(io.StringIO()):
            rc = run.execute()
        self.assertEqual(rc, 0)
        sends = [c for c in fake.calls if c[0] == "send"]
        self.assertEqual(len(sends), 1)
        self.assertIn("[STEP_ID: S1] Connection dropped.", sends[0][-1])
        self.assertEqual(sleeps, [5])
        saved = json.loads(state.read_text(encoding="utf-8"))
        self.assertEqual(saved["steps"]["S1"]["status"], "DONE")

    def test_network_error_retry_cap_is_two(self):
        fake = FakePaseo()
        fake.wait_status = "error"
        fake.error_message = "connection closed"
        run, state = self.make_run([self.step("S1")], fake)
        sleeps = []
        with mock.patch.object(oh.time, "sleep", side_effect=sleeps.append), \
                contextlib.redirect_stdout(io.StringIO()):
            rc = run.execute()
        self.assertEqual(rc, 1)
        sends = [c for c in fake.calls if c[0] == "send"]
        self.assertEqual(len(sends), 2)
        self.assertEqual(sleeps, [5, 10])
        saved = json.loads(state.read_text(encoding="utf-8"))
        self.assertIn("worker status: connection closed", saved["steps"]["S1"]["error"])

    def test_wait_worker_missing_failed_and_timeout(self):
        fake = FakePaseo()
        run, state = self.make_run([self.step("S1")], fake)
        with self.assertRaises(oh.RunError) as ctx:
            run.wait_worker("missing", "S1", 5)
        self.assertIn("worker status: worker unavailable", str(ctx.exception))
        fake.agents["a1"] = "S1"
        fake.wait_status = "failed"
        with self.assertRaises(oh.RunError) as ctx:
            run.wait_worker("a1", "S1", 5)
        self.assertIn("worker status: failed", str(ctx.exception))
        fake.wait_status = "running"
        with self.assertRaises(oh.RunError) as ctx:
            run.wait_worker("a1", "S1", 0)
        self.assertEqual(ctx.exception.code, 124)
        self.assertIn("timeout after 0s", str(ctx.exception))

    def test_retry_deadline_expiry_does_not_send(self):
        fake = FakePaseo()
        fake.wait_status = "error"
        fake.error_message = "network timeout"
        run, state = self.make_run([self.step("S1", timeout=5)], fake)
        clock = {"t": 0.0}

        def fake_monotonic():
            return clock["t"]

        def fake_sleep(sec):
            clock["t"] += sec

        with mock.patch.object(oh.time, "monotonic", side_effect=fake_monotonic), \
                mock.patch.object(oh.time, "sleep", side_effect=fake_sleep), \
                contextlib.redirect_stdout(io.StringIO()):
            rc = run.execute()
        self.assertEqual(rc, 124)
        self.assertEqual([c for c in fake.calls if c[0] == "send"], [])
        saved = json.loads(state.read_text(encoding="utf-8"))
        self.assertEqual(saved["stop_reason"], "timeout")
        self.assertIn("timeout after 5s", saved["steps"]["S1"]["error"])

    def test_unexpected_statuses_fail_immediately_without_polling(self):
        for index, status in enumerate(["failed", "cancelled", "stopped", "weird"]):
            fake = FakePaseo()
            fake.wait_status = status
            run, state = self.make_run(
                [self.step("S1")], fake, state_name=f"state-u{index}.json")
            sleep = mock.Mock()
            with mock.patch.object(oh.time, "sleep", sleep), \
                    contextlib.redirect_stdout(io.StringIO()):
                rc = run.execute()
            self.assertEqual(rc, 1)
            sleep.assert_not_called()
            saved = json.loads(state.read_text(encoding="utf-8"))
            self.assertIn(f"worker status: {status}", saved["steps"]["S1"]["error"])

    def test_review_network_retry_uses_rev_tag(self):
        fake = FakePaseo()
        fake.status_by_step = {"S1": "idle", "S1-rev1": "error"}
        fake.after_send_status_by_step = {"S1-rev1": "idle"}
        fake.error_message = "network timeout"
        run, state = self.make_run(
            [self.step("S1", review=True, review_provider="r/m")], fake)
        sleeps = []
        with mock.patch.object(oh.time, "sleep", side_effect=sleeps.append), \
                contextlib.redirect_stdout(io.StringIO()):
            rc = run.execute()
        self.assertEqual(rc, 0)
        sends = [c for c in fake.calls if c[0] == "send"]
        self.assertEqual(len(sends), 1)
        self.assertIn("[STEP_ID: S1-rev1] Connection dropped.", sends[0][-1])
        self.assertEqual(sleeps, [5])

    def test_fix_network_retry_uses_fix_tag(self):
        fake = FakePaseo(replies={
            "S1-rev1": "ID: S1-rev1\nStatus: needs-fix\nFindings: bug",
        })
        fake.status_by_step = {"S1": "idle", "S1-rev1": "idle", "S1-fix1": "error"}
        fake.after_send_status_by_step = {"S1-fix1": "idle"}
        fake.error_message = "connection closed"
        run, state = self.make_run(
            [self.step("S1", review=True, review_provider="r/m")], fake)
        sleeps = []
        with mock.patch.object(oh.time, "sleep", side_effect=sleeps.append), \
                contextlib.redirect_stdout(io.StringIO()):
            rc = run.execute()
        self.assertEqual(rc, 0)
        sends = [c for c in fake.calls if c[0] == "send"]
        self.assertEqual(len(sends), 2)
        self.assertIn("[STEP_ID: S1-fix1] Connection dropped.", sends[0][-1])
        self.assertIn("[STEP_ID: S1-rev2]", sends[1][-1])
        self.assertEqual(sleeps, [5])

    def test_unignored_state_path_inside_git_repo_not_flagged(self):
        repo = self.dir / "repo"
        repo.mkdir()

        def git(*args):
            return subprocess.run(
                ["git", *args], cwd=repo, check=True, capture_output=True, text=True)

        git("init")
        git("config", "user.email", "test@example.com")
        git("config", "user.name", "Test")
        (repo / "src").mkdir()
        (repo / "src" / "a.py").write_text("x = 1\n", encoding="utf-8")
        git("add", "src/a.py")
        git("commit", "-m", "init")
        plan = self.write_plan(
            [self.step("S1", review=True, review_provider="r/m",
                       require_change=False)], cwd=repo)
        state = repo / "state.json"
        run = oh.Run(plan, state)
        state.write_text("{}", encoding="utf-8")
        with oh.working_dir(str(repo)):
            snap = oh.snapshot()
        run.state["snapshots"]["S1"] = snap
        run.state["review_snapshots"]["S1"] = snap
        run.state["fix_snapshots"]["S1"] = snap
        run.save()
        step = run.steps[0]
        row = run._new_row()
        changed, rc, error = run.check_review_files(step, row)
        self.assertEqual(rc, 0, error)
        self.assertEqual(changed, [])
        run.check_step_files(step, row)
        self.assertEqual(row["check_rc"], 0)
        self.assertEqual(row["changed"], [])
        run.check_fix_files(step, row)
        self.assertEqual(row["check_rc"], 0)
        self.assertEqual(row["changed"], [])
        for call, needle in [
            (run.check_review_files, "review file check failed"),
            (run.check_step_files, "file check failed"),
            (run.check_fix_files, "file check failed"),
        ]:
            state.write_text("tampered", encoding="utf-8")
            with self.assertRaises(oh.RunError) as ctx:
                call(step, row)
            self.assertIn(needle, str(ctx.exception))
            self.assertIn("state.json", str(ctx.exception))

    def test_in_repo_state_path_full_flow_no_false_unexpected(self):
        repo = self.dir / "repo"
        repo.mkdir()

        def git(*args):
            return subprocess.run(
                ["git", *args], cwd=repo, check=True, capture_output=True, text=True)

        git("init")
        git("config", "user.email", "test@example.com")
        git("config", "user.name", "Test")
        (repo / "src").mkdir()
        (repo / "src" / "a.py").write_text("x = 1\n", encoding="utf-8")
        git("add", "src/a.py")
        git("commit", "-m", "init")
        plan = self.write_plan(
            [self.step("S1", review=True, review_provider="r/m",
                       require_change=False)], cwd=repo)
        state = repo / "state.json"
        fake = FakePaseo(replies={
            "S1-rev1": "ID: S1-rev1\nStatus: needs-fix\nFindings: bug",
        })
        with mock.patch.object(oh, "run_paseo", side_effect=fake), \
                contextlib.redirect_stdout(io.StringIO()):
            run = oh.Run(plan, state)
            rc = run.execute()
        self.assertEqual(rc, 0)
        saved = json.loads(state.read_text(encoding="utf-8"))
        self.assertEqual(saved["steps"]["S1"]["status"], "DONE")
        self.assertEqual(saved["steps"]["S1"]["review_status"], "pass")
        self.assertTrue(saved["steps"]["S1"]["fix_done"])
        self.assertTrue(saved["steps"]["S1"]["rereview_done"])
        self.assertEqual(saved["steps"]["S1"]["error"], "")
        self.assertNotIn("state.json", saved["steps"]["S1"]["changed"])

    def test_legacy_state_with_verify_baseline_loads(self):
        plan = self.write_plan([self.step("S1")])
        row = self.row(status="DONE", agent_id="impl-1")
        state = self.make_state(plan, "r1", {"S1": row}, snapshots={
            "S1": {"git": True, "head": "h0", "files": {}}})
        fake = FakePaseo()
        with mock.patch.object(oh, "run_paseo", side_effect=fake), \
                contextlib.redirect_stdout(io.StringIO()):
            run = oh.Run(plan, state, "r1")
            rc = run.execute()
        self.assertEqual(rc, 0)
        self.assertEqual(run.state["steps"]["S1"]["status"], "DONE")


class WriteBriefTest(HelperTestBase):
    def setUp(self):
        super().setUp()
        patch = mock.patch.object(oh.tempfile, "gettempdir", return_value=str(self.dir))
        patch.start()
        self.addCleanup(patch.stop)
        plan = self.write_plan([self.step("S1")])
        self.run_obj = oh.Run(plan, self.dir / "state.json")

    def test_impl_appends_when_plan_brief_has_verification_label(self):
        path = self.run_obj.write_brief(
            "S1", "Scope\n- **Verification:** run tests", kind="impl")
        text = path.read_text(encoding="utf-8")
        self.assertIn("Verification: pass | fail | skipped", text)
        self.assertIn("Status: done | blocked", text)

    def test_impl_skips_when_reply_format_present(self):
        brief = "ID: S1\nStatus: done | blocked\nVerification: pass | fail | skipped"
        text = self.run_obj.write_brief("S1", brief, kind="impl").read_text(encoding="utf-8")
        self.assertEqual(text.count("Verification: pass | fail | skipped"), 1)
        text2 = self.run_obj.write_brief("S1", "검증: 통과", kind="impl").read_text(encoding="utf-8")
        self.assertNotIn("Reply in <= 8 lines", text2)

    def test_review_appends_when_findings_label_present(self):
        path = self.run_obj.write_brief(
            "S1-rev1", "Review\n- **Findings:** check", kind="review")
        text = path.read_text(encoding="utf-8")
        self.assertIn("Status: pass | needs-fix", text)
        self.assertIn("Findings: <critical", text)

    def test_review_skips_when_status_format_present(self):
        text = self.run_obj.write_brief(
            "S1-rev1", "Status: pass | needs-fix", kind="review").read_text(encoding="utf-8")
        self.assertEqual(text.count("Status: pass | needs-fix"), 1)
        text2 = self.run_obj.write_brief(
            "S1-rev1", "상태: 통과 | 수정필요", kind="review").read_text(encoding="utf-8")
        self.assertNotIn("Reply in <= 8 lines", text2)


class ReviewBriefTest(HelperTestBase):
    def test_base_commit_and_scoped_diff_instruction(self):
        plan = self.write_plan([self.step("S1", review=True, review_provider="r/m")])
        run = oh.Run(plan, self.dir / "state.json")
        run.state["snapshots"]["S1"] = {"git": True, "head": "abc123", "files": {}}
        step = run.steps[0]
        row = run._new_row()
        row["changed"] = ["src/a.py"]
        text = run.review_brief(step, row)
        self.assertIn("Base commit (HEAD): abc123", text)
        self.assertIn("git diff abc123 -- <files>", text)
        self.assertIn("untracked files directly", text)
        run.state["snapshots"]["S1"]["head"] = ""
        text2 = run.review_brief(step, row)
        self.assertNotIn("Base commit (HEAD):", text2)
        self.assertIn("git diff <base> -- <files>", text2)


class IsTestPathTest(unittest.TestCase):
    def test_precise_detection(self):
        for path in ["latest.py", "contest.py", "inspector.py", "respect.py",
                     "src/attest.py", "src/specimen.py", "README.md"]:
            self.assertFalse(oh.is_test_path(path), path)
        for path in [
            "test/foo.py", "tests/foo.py", "src/__tests__/a.js",
            "spec/foo.py", "specs/foo.py", "src/tests/a.py",
            "test_foo.py", "src/foo_test.py", "src/foo.test.js",
            "src/foo_spec.py", "src/foo.spec.ts", "test.py", "spec.rb",
            "src\\tests\\test_x.py", "src\\foo_test.py", "TEST/foo.py",
            "Tests/foo.py", "src/Foo_TEST.PY", "src/Foo.TEST.JS",
        ]:
            self.assertTrue(oh.is_test_path(path), path)


class CleanupTest(HelperTestBase):
    def test_cleanup_removes_log_and_keeps_lock(self):
        names = [
            "orche-r1-a.json", "orche-r1-a.txt", "orche-r1-a.log",
            "orche-r1-a.lock", "orche-lock-r1.lock", "orche-r2-a.log",
        ]
        for name in names:
            (self.dir / name).write_text("x", encoding="utf-8")
        fake = FakePaseo(ls_items=[])
        out = io.StringIO()
        with mock.patch.object(oh, "run_paseo", side_effect=fake), \
                mock.patch.object(oh.tempfile, "gettempdir", return_value=str(self.dir)), \
                contextlib.redirect_stdout(out):
            oh.cmd_cleanup(oh.argparse.Namespace(run_id="r1"))
        self.assertFalse((self.dir / "orche-r1-a.json").exists())
        self.assertFalse((self.dir / "orche-r1-a.txt").exists())
        self.assertFalse((self.dir / "orche-r1-a.log").exists())
        self.assertTrue((self.dir / "orche-r1-a.lock").exists())
        self.assertTrue((self.dir / "orche-lock-r1.lock").exists())
        self.assertTrue((self.dir / "orche-r2-a.log").exists())
        self.assertIn("ARCHIVED: 0", out.getvalue())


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
