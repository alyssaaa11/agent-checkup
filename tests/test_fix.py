"""fix.py: propose, apply, remove, undo-all. Run: python3 -m unittest discover -s tests"""
from __future__ import annotations

import json
import os
import subprocess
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
import agents_md  # noqa: E402
import core  # noqa: E402
import fix  # noqa: E402

SIG = "Bash|npm test|error: cannot find module <s>"


class Base(unittest.TestCase):
    def setUp(self):
        self.data = tempfile.TemporaryDirectory()
        self.proj = tempfile.TemporaryDirectory()
        os.makedirs(os.path.join(self.proj.name, ".git"))
        os.environ["AGENT_CHECKUP_DATA"] = self.data.name
        self.p = self.proj.name
        self._saved = {k: sys.modules.get(k, "absent") for k in ("predict", "history")}

    def tearDown(self):
        os.environ.pop("AGENT_CHECKUP_DATA", None)
        for k, v in self._saved.items():
            if v == "absent":
                sys.modules.pop(k, None)
            else:
                sys.modules[k] = v
        self.data.cleanup()
        self.proj.cleanup()

    def add_failure(self, session, cmd="npm test", err="Exit code 1\nError: Cannot find module 'x'", n=1):
        for _ in range(n):
            core.append_fact(core.failure_fact("Bash", {"command": cmd}, err, ts=core.iso(), session=session, cwd=self.p))

    def seed(self):
        self.add_failure("s1", n=2)
        self.add_failure("s2", n=2)
        self.add_failure("s0")                       # a pattern needs 3 sessions
        self.add_failure("s3", cmd="ls nope", err="Exit code 2\nls: cannot access 'nope'")   # one-off, not a pattern
        core.append_fact({"ts": core.iso(), "event": "SessionEnd", "session": "s4", "cwd": self.p, "project": self.p})

    def fake_predict(self):
        calls = {"save": [], "removed": []}
        m = types.ModuleType("predict")
        m.save = lambda *a, **k: calls["save"].append((a, k)) or {"id": "pr-1", "fix_id": a[1], "status": "pending"}
        m.mark_removed = lambda fid: calls["removed"].append(fid) or {"fix_id": fid, "status": "removed"}
        sys.modules["predict"] = m
        return calls

    def cli(self, *args):
        env = dict(os.environ, AGENT_CHECKUP_DATA=self.data.name)
        r = subprocess.run([sys.executable, str(ROOT / "scripts" / "fix.py"), *args], capture_output=True, text=True,
                           env=env, cwd=self.p)
        return r.returncode, json.loads(r.stdout)


class FixIdTests(Base):
    def test_stable_and_shaped(self):
        a = fix.fix_id_for("/x/p", SIG)
        self.assertEqual(a, fix.fix_id_for("/x/p", SIG))
        self.assertRegex(a, r"^fx-[0-9a-f]{8}$")
        self.assertNotEqual(a, fix.fix_id_for("/x/q", SIG))
        self.assertNotEqual(a, fix.fix_id_for("/x/p", SIG + "z"))


class ProposeTests(Base):
    def test_lists_patterns_with_numbers(self):
        self.seed()
        out = fix.propose(self.p)
        self.assertEqual(out["history"], "not requested")
        self.assertEqual(len(out["proposals"]), 1)
        pr = out["proposals"][0]
        self.assertEqual((pr["count"], pr["sessions"], pr["before_count"], pr["before_sessions"]), (5, 3, 3, 3))
        self.assertEqual(pr["before_rate"], 100.0)
        self.assertEqual(pr["expected_rate"], 20.0)
        self.assertEqual(pr["fix_id"], fix.fix_id_for(self.p, pr["signature"]))
        self.assertTrue(pr["examples"])

    def test_skips_patterns_with_active_fix(self):
        self.seed()
        sig = fix.propose(self.p)["proposals"][0]["signature"]
        fix.apply(self.p, sig, "Install first.")
        out = fix.propose(self.p)
        self.assertEqual(out["proposals"], [])
        self.assertEqual(len(out["active_fixes"]), 1)
        fix.remove(self.p, out["active_fixes"][0])
        self.assertEqual(len(fix.propose(self.p)["proposals"]), 1)    # back once the fix is removed

    def test_other_project_facts_ignored(self):
        self.seed()
        other = tempfile.TemporaryDirectory()
        try:
            os.makedirs(os.path.join(other.name, ".git"))
            self.assertEqual(fix.propose(other.name)["proposals"], [])
        finally:
            other.cleanup()

    def test_history_unavailable(self):
        self.seed()
        sys.modules["history"] = None
        out = fix.propose(self.p, use_history=True)
        self.assertEqual(out["history"], "unavailable")
        self.assertEqual(len(out["proposals"]), 1)

    def test_history_merged_and_deduped(self):
        self.seed()
        live = core.load_facts(project=self.p)[0]
        past = [dict(live, source="history", session="old%d" % i, tool_use_id="h%d" % i) for i in range(3)]
        dup = dict(live, source="history", tool_use_id=live.get("tool_use_id") or "zz")
        h = types.ModuleType("history")
        h.load = lambda project=None, since=None: (past + [dict(past[0])], 10)
        sys.modules["history"] = h
        out = fix.propose(self.p, use_history=True)
        self.assertEqual(out["history"], "included")
        self.assertEqual(out["sessions"], 10)
        self.assertEqual(out["proposals"][0]["count"], 5 + 4)    # 5 live + 4 history (no tool_use_id on the live ones)


class ApplyRemoveTests(Base):
    def test_apply_writes_block_line_and_prediction(self):
        self.seed()
        calls = self.fake_predict()
        sig = fix.propose(self.p)["proposals"][0]["signature"]
        out = fix.apply(self.p, sig, "Run npm install if node_modules is missing.", days=5)
        text = Path(self.p, "AGENTS.md").read_text()
        self.assertIn(out["fix_id"], text)
        self.assertIn("Run npm install if node_modules is missing.", text)
        self.assertIn("100.0 -> 20.0", text)
        self.assertEqual(Path(self.p, "CLAUDE.md").read_text(), "@AGENTS.md\n")
        self.assertTrue(out["claude_line_added"])
        (args, kwargs), = calls["save"]
        self.assertEqual(args[0], self.p)
        self.assertEqual(args[1], out["fix_id"])
        self.assertEqual(args[3], [sig])
        self.assertEqual(args[5:8], (5, 5, 20.0))   # fallback numbers; the real predict recounts chances
        self.assertEqual(kwargs["days"], 5)
        self.assertEqual(out["prediction"]["status"], "pending")

    def test_apply_twice_replaces(self):
        self.seed()
        sig = fix.propose(self.p)["proposals"][0]["signature"]
        fix.apply(self.p, sig, "First.")
        out = fix.apply(self.p, sig, "Second.")
        text = Path(self.p, "AGENTS.md").read_text()
        self.assertIn("Second.", text)
        self.assertNotIn("First.", text)
        self.assertFalse(out["claude_line_added"])

    def test_works_without_predict(self):
        self.seed()
        sys.modules["predict"] = None
        sig = fix.propose(self.p)["proposals"][0]["signature"]
        out = fix.apply(self.p, sig, "Install first.")
        self.assertIsNone(out["prediction"])
        self.assertIn("predict.py", out["note"])
        self.assertIn(out["fix_id"], Path(self.p, "AGENTS.md").read_text())
        res = fix.remove(self.p, out["fix_id"])
        self.assertIsNone(res["prediction"])

    def test_predict_failure_does_not_lose_rule(self):
        self.seed()
        m = types.ModuleType("predict")
        m.save = lambda *a, **k: 1 / 0
        sys.modules["predict"] = m
        sig = fix.propose(self.p)["proposals"][0]["signature"]
        out = fix.apply(self.p, sig, "Install first.")
        self.assertIsNone(out["prediction"])
        self.assertIn("failed", out["note"])
        self.assertTrue(agents_md.list_blocks(self.p))

    def test_real_predict_if_present(self):
        if not (ROOT / "scripts" / "predict.py").exists():
            self.skipTest("predict.py not written yet")
        sys.modules.pop("predict", None)
        self.seed()
        sig = fix.propose(self.p)["proposals"][0]["signature"]
        out = fix.apply(self.p, sig, "Install first.")
        self.assertIsNotNone(out["prediction"], out.get("note"))
        res = fix.remove(self.p, out["fix_id"])
        self.assertEqual(res["prediction"]["status"], "removed")

    def test_unknown_signature_and_empty_rule(self):
        self.seed()
        with self.assertRaises(fix.FixError):
            fix.apply(self.p, "Bash|x|never seen", "Rule.")
        with self.assertRaises(fix.FixError):
            fix.apply(self.p, SIG, "   ")
        self.assertFalse(Path(self.p, "AGENTS.md").exists())

    def test_remove_marks_prediction_and_keeps_user_lines(self):
        self.seed()
        calls = self.fake_predict()
        Path(self.p, "AGENTS.md").write_bytes(b"# Mine\nkeep")
        sig = fix.propose(self.p)["proposals"][0]["signature"]
        out = fix.apply(self.p, sig, "Install first.")
        res = fix.remove(self.p, out["fix_id"])
        self.assertEqual(calls["removed"], [out["fix_id"]])
        self.assertEqual(res["prediction"]["status"], "removed")
        self.assertEqual(Path(self.p, "AGENTS.md").read_bytes(), b"# Mine\nkeep")
        with self.assertRaises(fix.FixError):
            fix.remove(self.p, out["fix_id"])

    def test_undo_all(self):
        self.seed()
        calls = self.fake_predict()
        Path(self.p, "CLAUDE.md").write_bytes(b"mine\n")
        sig = fix.propose(self.p)["proposals"][0]["signature"]
        out = fix.apply(self.p, sig, "Install first.")
        res = fix.undo_all(self.p)
        self.assertEqual(res["removed"], [out["fix_id"]])
        self.assertEqual(calls["removed"], [out["fix_id"]])
        self.assertEqual(Path(self.p, "CLAUDE.md").read_bytes(), b"mine\n")


class CliTests(Base):
    def test_round_trip(self):
        self.seed()
        sys.modules.pop("predict", None)
        code, out = self.cli("propose", "--project", self.p, "--json")
        self.assertEqual(code, 0)
        sig = out["proposals"][0]["signature"]
        code, out = self.cli("apply", "--project", self.p, "--signature", sig, "--rule", "Install first.", "--expected", "10")
        self.assertEqual(code, 0, out)
        self.assertEqual(out["expected_rate"], 10.0)
        fid = out["fix_id"]
        self.assertIn(fid, Path(self.p, "AGENTS.md").read_text())
        code, out = self.cli("propose", "--project", self.p, "--history", "--json")
        self.assertEqual(out["proposals"], [])
        self.assertIn(out["history"], ("unavailable", "included"))
        code, out = self.cli("remove", fid, "--project", self.p)
        self.assertEqual((code, out["removed"]), (0, fid))
        code, out = self.cli("undo-all", "--project", self.p)
        self.assertEqual(code, 0)
        self.assertFalse(Path(self.p, "AGENTS.md").exists())

    def test_errors_are_json_exit_1(self):
        for args in (["remove", "fx-00000000", "--project", self.p], ["apply", "--project", self.p], ["bogus"], []):
            code, out = self.cli(*args)
            self.assertEqual(code, 1, args)
            self.assertIn("error", out)

    def test_default_project_is_cwd(self):
        self.seed()
        code, out = self.cli("propose")
        self.assertEqual(os.path.realpath(out["project"]), os.path.realpath(self.p))


if __name__ == "__main__":
    unittest.main()
