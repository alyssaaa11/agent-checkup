"""checkup.py: the report. Run: python3 -m unittest discover -s tests"""
from __future__ import annotations

import contextlib
import io
import json
import os
import sys
import tempfile
import types
import unittest
tempfile.tempdir = os.path.realpath(tempfile.gettempdir())   # macOS /var -> /private/var: projects are real paths
os.environ.setdefault("AGENT_CHECKUP_PROJECTS", tempfile.mkdtemp(prefix="no-transcripts-"))   # never read real ~/.claude
os.environ["AGENT_CHECKUP_NO_CACHE"] = "1"
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
import core  # noqa: E402
import checkup  # noqa: E402
import history  # noqa: E402


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        os.environ["AGENT_CHECKUP_DATA"] = str(Path(self.tmp.name) / "data")
        self.proj = Path(self.tmp.name) / "app"
        (self.proj / ".git").mkdir(parents=True)
        self.project = str(self.proj)
        self.saved_predict = checkup.predict
        self.n = 0

    def tearDown(self):
        checkup.predict = self.saved_predict
        os.environ.pop("AGENT_CHECKUP_DATA", None)
        self.tmp.cleanup()

    def add_failure(self, session, error, command="npm test", tool="Bash"):
        self.n += 1
        core.append_fact(core.failure_fact(tool, {"command": command}, error, ts=core.iso(), session=session,
                                           cwd=self.project, tool_use_id=f"id{self.n}"))

    def other_event(self, session):
        core.append_fact({"ts": core.iso(), "event": "SessionEnd", "session": session, "cwd": self.project,
                          "project": self.project})

    def run_main(self, *args):
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            checkup.main(["--project", self.project, *args])
        return buf.getvalue()


class ReportTests(Base):
    def test_numbers(self):
        for s in ("a", "b"):
            self.add_failure(s, "Exit code 1\nModuleNotFoundError: No module named foo")
        self.add_failure("a", "Exit code 1\nModuleNotFoundError: No module named foo")
        self.add_failure("c", "Exit code 2\nfatal: not a git repository", command="git status")
        self.other_event("d")
        self.other_event("e")  # sessions with no failures still count
        r = checkup.build(self.project)
        self.assertEqual((r["failures"], r["sessions"], r["per100"]), (4, 5, 80.0))
        self.assertIn("4 failures in 5 sessions (80.0 per 100 sessions)", checkup.render(r))

    def test_noise_not_counted(self):
        self.add_failure("a", "Exit code 1", command="grep foo bar.txt")
        self.add_failure("a", "Exit code 2\nreal error here")
        self.assertEqual(checkup.build(self.project)["failures"], 1)

    def test_top_causes_order_and_limit(self):
        for i in range(4):
            self.add_failure("s1", "Exit code 1\nerror alpha happened", command="make")
        for i in range(2):
            self.add_failure("s2", "Exit code 1\nerror beta happened", command="cargo build")
        for s in ("s3", "s4", "s5"):
            self.add_failure(s, "Exit code 1\nerror gamma happened", command="go run")
        self.add_failure("s6", "Exit code 1\nerror delta happened", command="pip install")
        top = checkup.build(self.project)["top_causes"]
        self.assertEqual(len(top), 3)
        self.assertEqual([c["count"] for c in top], [4, 3, 2])
        self.assertIn("alpha", top[0]["label"])
        self.assertEqual(top[1]["sessions"], 3)
        self.assertIn("gamma", top[1]["example"])

    def test_patterns_listed(self):
        for s in ("a", "b", "c"):
            self.add_failure(s, "Exit code 1\nerror repeated thing")
        text = checkup.render(checkup.build(self.project))
        self.assertIn("Mistakes your agents repeat:", text)
        self.assertIn("P1:", text)

    def test_empty(self):
        text = checkup.render(checkup.build(self.project))
        self.assertIn("no sessions seen yet", text)
        self.assertIn("--history", text)

    def test_json_shape(self):
        self.add_failure("a", "Exit code 1\nboom")
        out = json.loads(self.run_main("--json"))
        self.assertEqual(set(out), {"project", "days", "history", "failures", "sessions", "per100", "blocked",
                                    "top_causes", "patterns", "predictions", "receipts"})
        self.assertEqual(out["failures"], 1)
        self.assertEqual(set(out["top_causes"][0]), {"signature", "label", "count", "sessions", "example"})

    def test_blocked_by_user_or_setup_not_counted(self):
        self.add_failure("a", "<tool_use_error>Blast Radius held this command and did not run it: the user pressed Cancel.")
        self.add_failure("a", "PreToolUse:Bash hook error: [uv run x.py]: SECURITY: Blocked: zero-access pattern")
        self.add_failure("a", '{"error":"Workflow is not available in MCP. Enable MCP access from the workflow card"}')
        self.add_failure("a", "Exit code 1\nboom")
        out = json.loads(self.run_main("--json"))
        self.assertEqual(out["failures"], 1)
        self.assertEqual(out["blocked"], {"you cancelled or did not answer": 1, "blocked by your hook": 1,
                                          "not switched on in your setup": 1})
        self.assertIn("Not counted (blocked by you or your setup", self.run_main())

    def test_other_project_excluded_unless_all(self):
        self.add_failure("a", "Exit code 1\nboom")
        core.append_fact(core.failure_fact("Bash", {"command": "x"}, "Exit code 1\nelsewhere", ts=core.iso(),
                                           session="z", cwd=self.tmp.name + "/elsewhere"))
        self.assertEqual(checkup.build(self.project)["failures"], 1)
        self.assertEqual(checkup.build(None)["failures"], 2)

    def test_works_without_predict(self):
        checkup.predict = None
        self.add_failure("a", "Exit code 1\nboom")
        r = checkup.build(self.project)
        self.assertEqual(r["predictions"], [])
        self.assertNotIn("Predictions:", checkup.render(r))

    def test_predict_error_is_ignored(self):
        def boom(project=None):
            raise RuntimeError("x")
        checkup.predict = types.SimpleNamespace(check=boom)
        self.assertEqual(checkup.build(self.project)["predictions"], [])


class PredictionTests(Base):
    def rec(self, fix_id, status, after, title="Use uv", final=None):
        return {"id": fix_id, "fix_id": fix_id, "title": title, "status": status, "before_rate": 100.0,
                "final": status in ("hit", "missed") if final is None else final,
                "expected_rate": 20.0, "after_rate": after, "after_count": 1, "after_sessions": 5,
                "deadline": "2026-12-01T00:00:00+00:00"}

    def test_hit_missed_pending_lines(self):
        recs = [self.rec("fx-hit", "hit", 15.0), self.rec("fx-miss", "missed", 60.0, "Bad fix"),
                self.rec("fx-wait", "pending", 10.0, "New fix"), self.rec("fx-gone", "removed", 0.0)]
        seen = []
        checkup.predict = types.SimpleNamespace(check=lambda project=None: seen.append(project) or recs)
        r = checkup.build(self.project)
        self.assertEqual(seen, [self.project])
        text = checkup.render(r)
        self.assertIn("HIT: fx-hit Use uv", text)
        self.assertIn("MISSED: fx-miss Bad fix", text)
        self.assertIn("To remove it: /agent-checkup:fix remove fx-miss", text)
        self.assertIn("PENDING: fx-wait", text)
        self.assertNotIn("fx-gone", text)
        self.assertNotIn("remove fx-hit", text)
        self.assertNotIn("remove fx-wait", text)

    def test_receipt_for_hit_only(self):
        checkup.predict = types.SimpleNamespace(check=lambda project=None: [
            self.rec("fx-hit", "hit", 15.0), self.rec("fx-miss", "missed", 60.0)])
        r = checkup.build(self.project)
        self.assertEqual(len(r["receipts"]), 1)
        self.assertIn("Predicted -80%, measured -85%", r["receipts"][0])
        self.assertIn("/plugin marketplace add <owner>/agent-checkup", r["receipts"][0])
        self.assertIn("100.0 -> 15.0", r["receipts"][0])


class HistoryFlagTests(Base):
    def test_history_adds_past_sessions_and_dedupes(self):
        root = Path(self.tmp.name) / "projects"
        ts = core.iso()
        cwd = str(self.proj / "src")
        lines = []
        for sid in ("h1", "h2"):
            lines.append({"type": "assistant", "sessionId": sid, "cwd": cwd, "timestamp": ts, "message": {"content": [
                {"type": "tool_use", "id": "u" + sid, "name": "Bash", "input": {"command": "pytest"}}]}})
            lines.append({"type": "user", "sessionId": sid, "cwd": cwd, "timestamp": ts, "message": {"content": [
                {"type": "tool_result", "tool_use_id": "u" + sid, "is_error": True, "content": "Exit code 1\nold trouble"}]}})
        (root / "p").mkdir(parents=True)
        (root / "p" / "x.jsonl").write_text("\n".join(json.dumps(l) for l in lines) + "\n")
        # one failure also seen live, with the same tool_use_id: counted once
        core.append_fact(core.failure_fact("Bash", {"command": "pytest"}, "Exit code 1\nold trouble", ts=ts,
                                           session="h1", cwd=cwd, tool_use_id="uh1"))
        orig = history.default_root
        history.default_root = lambda: root
        try:
            plain = checkup.build(self.project)
            full = checkup.build(self.project, use_history=True)
        finally:
            history.default_root = orig
        self.assertEqual((plain["failures"], plain["sessions"]), (1, 1))
        self.assertEqual((full["failures"], full["sessions"]), (2, 2))
        self.assertTrue(full["history"])


class NewStatusTests(PredictionTests):
    def test_unclear_comparison_and_luck(self):
        hit = dict(self.rec("fx-hit", "hit", 0.0), p=0.012, before_count=3, before_sessions=3, after_count=0,
                   after_sessions=6)
        unclear = dict(self.rec("fx-unc", "unclear", 0.0, "Maybe"), note="a mistake left unfixed dropped too")
        ctl = dict(self.rec("fx-ctl", "control", 0.0, "Left alone"), kind="control", dropped=True)
        checkup.predict = types.SimpleNamespace(check=lambda project=None: [hit, unclear, ctl])
        r = checkup.build(self.project)
        text = checkup.render(r)
        self.assertIn("chance this is luck: 1%", text)
        self.assertIn("0 of 6 had the mistake; before: 3 of 3", text)
        self.assertIn("UNCLEAR: fx-unc Maybe", text)
        self.assertIn("a mistake left unfixed dropped too", text)
        self.assertIn("LEFT UNFIXED FOR COMPARISON: fx-ctl", text)
        self.assertIn("dropped on its own", text)
        self.assertNotIn("remove fx-unc", text)
        self.assertEqual(len(r["receipts"]), 1)
        self.assertIn("3 of 3 before, 0 of 6 after", r["receipts"][0])


class EarlyHitTests(PredictionTests):
    def test_early_hit_shows_on_track_and_gets_no_receipt(self):
        recs = [self.rec("fx-early", "hit", 0.0, final=False)]
        stub = types.ModuleType("predict")
        stub.check = lambda project=None, now=None: recs
        old = sys.modules.get("predict")
        checkup.predict = stub
        try:
            r = checkup.build(self.project)
            self.assertEqual(r["receipts"], [])
            self.assertIn("ON TRACK (not final until 2026-12-01)", checkup.render(r))
        finally:
            checkup.predict = old if old is not None else checkup.predict


if __name__ == "__main__":
    unittest.main()


class LongTracebackTests(unittest.TestCase):
    """A long Python crash used to be cut to its first 900 characters, losing the last line that names the error, so
    unrelated crashes all grouped as 'traceback (most recent call last):' (label round 2, N5)."""

    def crash(self, final: str) -> dict:
        frames = "".join(f'  File "/x/mod{i}.py", line {i}, in f{i}\n    do_something_long(argument_{i})\n' for i in range(40))
        return core.failure_fact("Bash", {"command": "python3 run.py"}, f"Exit code 1\nTraceback (most recent call last):\n{frames}{final}",
                                 ts="2026-11-29T10:00:00+01:00", session="s1", cwd="/tmp")

    def test_long_traceback_keeps_its_final_error_line(self):
        f = self.crash("TimeoutError: timed out")
        self.assertLessEqual(len(f["error"]), 900)
        self.assertEqual(core.error_line(f["error"]), "TimeoutError: timed out")

    def test_different_long_crashes_get_different_signatures(self):
        a, b = self.crash("TimeoutError: timed out"), self.crash("KeyError: 'yaw'")
        self.assertNotEqual(core.signature(a), core.signature(b))
