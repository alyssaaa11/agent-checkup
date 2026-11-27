"""Full cycle on a temp project, through the CLIs: capture -> checkup -> propose -> apply -> hit / missed -> remove -> undo-all.
Time is moved by rewriting timestamps in the temp data folder, so nothing waits and nothing real is touched.
Run: /usr/bin/python3 -m unittest discover -s tests"""
from __future__ import annotations

import datetime as dt
import json
import os
import subprocess
import sys
import tempfile
import unittest
tempfile.tempdir = os.path.realpath(tempfile.gettempdir())   # macOS /var -> /private/var: projects are real paths
os.environ.setdefault("AGENT_CHECKUP_PROJECTS", tempfile.mkdtemp(prefix="no-transcripts-"))   # never read real ~/.claude
os.environ["AGENT_CHECKUP_NO_CACHE"] = "1"
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "scripts"
sys.path.insert(0, str(SCRIPTS))
import core  # noqa: E402

NEEDED = ["capture.py", "checkup.py", "fix.py", "predict.py"]
MISSING = [n for n in NEEDED if not (SCRIPTS / n).exists()]

ERR_A = "Exit code 1\nModuleNotFoundError: No module named 'PIL'"
CMD_A = "python3 resize.py"
ERR_B = "Exit code 1\nnpm ERR! Missing script: \"build\""
CMD_B = "npm run build"
USER_AGENTS = "# My own rules\n- Be kind to the build.\n- Keep commits small.\n"
USER_CLAUDE = "# Claude notes\nUse tabs.\n"


class CycleBase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        t = Path(os.path.realpath(self.tmp.name))
        self.home = t / "home"
        self.home.mkdir()
        self.data = t / "data"
        self.data.mkdir()
        self.proj = t / "proj"
        (self.proj / ".git").mkdir(parents=True)
        self.P = str(self.proj)
        self.transcripts = t / "projects" / "proj"
        self.transcripts.mkdir(parents=True)
        self._old_projects = os.environ.get("AGENT_CHECKUP_PROJECTS")
        os.environ["AGENT_CHECKUP_PROJECTS"] = str(t / "projects")
        self.run_env = dict(os.environ, HOME=str(self.home), AGENT_CHECKUP_DATA=str(self.data),
                            PYTHONDONTWRITEBYTECODE="1")
        self.run_env.pop("CLAUDE_PLUGIN_DATA", None)
        self._old = os.environ.get("AGENT_CHECKUP_DATA")
        os.environ["AGENT_CHECKUP_DATA"] = str(self.data)

    def tearDown(self):
        os.environ["AGENT_CHECKUP_PROJECTS"] = self._old_projects or tempfile.mkdtemp(prefix="no-transcripts-")
        if self._old is None:
            os.environ.pop("AGENT_CHECKUP_DATA", None)
        else:
            os.environ["AGENT_CHECKUP_DATA"] = self._old
        self.tmp.cleanup()

    # ---- helpers
    def run_cli(self, script, *args, stdin="", ok=True):
        r = subprocess.run([sys.executable, str(SCRIPTS / script), *args], input=stdin, capture_output=True,
                           text=True, env=self.run_env, cwd=self.P, timeout=60)
        if ok:
            self.assertEqual(r.returncode, 0, f"{script} {args}\nstdout: {r.stdout}\nstderr: {r.stderr}")
        return r

    def run_json(self, script, *args):
        r = self.run_cli(script, *args)
        try:
            return json.loads(r.stdout)
        except ValueError:
            self.fail(f"{script} {args} did not print JSON: {r.stdout!r}")

    def hook_failure(self, session, command, error):
        payload = {"hook_event_name": "PostToolUseFailure", "session_id": session, "cwd": self.P,
                   "tool_name": "Bash", "tool_input": {"command": command}, "error": error,
                   "tool_use_id": "tu-" + session}
        self.run_cli("capture.py", stdin=json.dumps(payload))

    def hook_end(self, session):
        self.run_cli("capture.py", stdin=json.dumps({"hook_event_name": "SessionEnd", "session_id": session,
                                                     "cwd": self.P, "reason": "other"}))

    def shift_facts_back(self, days):
        """Make every saved fact older, so facts written later count as 'after the fix'."""
        for f in sorted((self.data / "facts").glob("*.jsonl")):
            out = []
            for line in f.read_text().splitlines():
                fact = json.loads(line)
                fact["ts"] = core.iso(core.parse_ts(fact["ts"]) - dt.timedelta(days=days))
                out.append(json.dumps(fact))
            f.write_text("\n".join(out) + "\n")

    def late_fact(self, session, ts, command=None, error=None):
        if command:
            core.append_fact(core.failure_fact("Bash", {"command": command}, error, ts=core.iso(ts), session=session,
                                               cwd=self.P))
        core.append_fact({"ts": core.iso(ts), "event": "SessionEnd", "session": session, "cwd": self.P,
                          "project": core.project_of(self.P), "reason": "other"})

    def transcript(self, session, ts, calls):
        """A fake Claude Code transcript: calls = [(command, error or None)]. Clean runs are chances too."""
        base = {"sessionId": session, "cwd": self.P}
        lines = [{**base, "type": "user", "timestamp": core.iso(ts), "message": {"role": "user", "content": "go"}}]
        for i, (cmd, err) in enumerate(calls):
            tid, t = "%s-%d" % (session, i), core.iso(ts + dt.timedelta(minutes=i + 1))
            lines.append({**base, "type": "assistant", "timestamp": t, "message": {"id": "m" + tid, "role": "assistant",
                          "content": [{"type": "tool_use", "id": tid, "name": "Bash", "input": {"command": cmd}}]}})
            lines.append({**base, "type": "user", "timestamp": t, "message": {"role": "user", "content": [
                {"type": "tool_result", "tool_use_id": tid, "is_error": err is not None, "content": err or "ok"}]}})
        (self.transcripts / (session + ".jsonl")).write_text("\n".join(json.dumps(x) for x in lines) + "\n")

    def seed_before(self):
        for s in ("s1", "s2", "s3"):
            for _ in range(2):
                self.hook_failure(s, CMD_A, ERR_A)
                self.hook_failure(s, CMD_B, ERR_B)
            self.hook_end(s)
        self.shift_facts_back(3)

    def propose(self):
        out = self.run_json("fix.py", "propose", "--project", self.P, "--json")
        items = out if isinstance(out, list) else next(v for v in out.values() if isinstance(v, list))
        found = {}
        for it in items:
            sig = it["signature"]
            if sig.startswith("Bash|python3|"):
                found["A"] = it
            elif sig.startswith("Bash|npm run|") or sig.startswith("Bash|npm|"):
                found["B"] = it
        return items, found

    def apply(self, item, rule):
        out = self.run_json("fix.py", "apply", "--project", self.P, "--signature", item["signature"], "--rule", rule)
        fid = out.get("fix_id") or out.get("id")
        self.assertTrue(fid and fid.startswith("fx-"), out)
        return fid

    def predictions(self):
        return core.read_json(self.data / "predictions.json", {}).get("predictions", [])

    def prediction(self, fid):
        return next(p for p in self.predictions() if p["fix_id"] == fid)

    def backdate_predictions(self):
        data = core.read_json(self.data / "predictions.json", {})
        n = core.now()
        for p in data["predictions"]:
            p["created"] = core.iso(n - dt.timedelta(days=2))
            p["deadline"] = core.iso(n - dt.timedelta(days=1))
        core.write_json(self.data / "predictions.json", data)


@unittest.skipIf(MISSING, f"scripts not present yet: {MISSING}")
class FullCycle(CycleBase):
    def test_cycle(self):
        agents, claude = self.proj / "AGENTS.md", self.proj / "CLAUDE.md"
        agents.write_text(USER_AGENTS)
        claude.write_text(USER_CLAUDE)
        self.seed_before()

        # 1. checkup shows the pattern
        report = self.run_json("checkup.py", "--json", "--project", self.P)
        self.assertIn("modulenotfounderror", json.dumps(report).lower())

        # 2. propose lists both mistakes
        _, found = self.propose()
        self.assertEqual(sorted(found), ["A", "B"], f"propose missed a pattern: {found}")
        for it in found.values():
            self.assertGreaterEqual(it["count"], 6)
            self.assertGreaterEqual(it["sessions"], 3)

        # 3. apply both
        fid_a = self.apply(found["A"], "Run Python scripts with uv and name every add-on in --with.")
        fid_b = self.apply(found["B"], "Check package.json scripts before running npm run.")
        text = agents.read_text()
        for fid in (fid_a, fid_b):
            self.assertIn(f"<!-- agent-checkup:fix {fid} -->", text)
            self.assertIn(f"<!-- /agent-checkup:fix {fid} -->", text)
        self.assertIn("Run Python scripts with uv", text)
        self.assertIn(USER_AGENTS.strip(), text)
        self.assertEqual(claude.read_text().count("@AGENTS.md"), 1)
        self.assertTrue(claude.read_text().startswith(USER_CLAUDE))

        # 4. predictions saved and pending
        pa, pb = self.prediction(fid_a), self.prediction(fid_b)
        self.assertEqual((pa["status"], pb["status"]), ("pending", "pending"))
        self.assertGreater(pa["before_count"], 0)
        statuses = {p["fix_id"]: p["status"] for p in self.run_json("predict.py", "check", "--project", self.P, "--json")}
        self.assertEqual(statuses, {fid_a: "pending", fid_b: "pending"})

        # 5. six new sessions after the fix run both commands: A now works every time, B keeps failing.
        #    (Sessions that never ran A would prove nothing: they had no chance to make the mistake.)
        self.backdate_predictions()
        base = core.now() - dt.timedelta(days=1, hours=-2)  # after "created" (2 days ago), before now
        for i in range(6):
            s, ts = "s%d" % (4 + i), base - dt.timedelta(hours=6 - i)
            self.transcript(s, ts, [(CMD_A, None), (CMD_B, ERR_B)])
            self.late_fact(s, ts + dt.timedelta(minutes=5), CMD_B, ERR_B)

        # 6. hit and missed, and checkup shows the removal line only for the missed one
        report_text = self.run_cli("checkup.py", "--project", self.P).stdout
        self.assertEqual(self.prediction(fid_a)["status"], "hit", self.predictions())
        self.assertEqual(self.prediction(fid_b)["status"], "missed", self.predictions())
        self.assertIn(f"/agent-checkup:fix remove {fid_b}", report_text)
        self.assertNotIn(f"/agent-checkup:fix remove {fid_a}", report_text)

        # 7. remove the missed fix: only its block goes
        self.run_cli("fix.py", "remove", fid_b, "--project", self.P)
        text = agents.read_text()
        self.assertNotIn(fid_b, text)
        self.assertIn(f"<!-- agent-checkup:fix {fid_a} -->", text)
        self.assertIn("- Be kind to the build.", text)
        self.assertIn("- Keep commits small.", text)
        self.assertEqual(self.prediction(fid_b)["status"], "removed")

        # 8. undo-all gives back both files exactly
        self.run_cli("fix.py", "undo-all", "--project", self.P)
        self.assertEqual(agents.read_text(), USER_AGENTS)
        self.assertEqual(claude.read_text(), USER_CLAUDE)

    def test_undo_all_removes_files_the_plugin_created(self):
        self.seed_before()
        _, found = self.propose()
        self.assertIn("A", found)
        self.apply(found["A"], "Run Python scripts with uv.")
        agents, claude = self.proj / "AGENTS.md", self.proj / "CLAUDE.md"
        self.assertTrue(agents.exists() and claude.exists())
        self.assertIn("@AGENTS.md", claude.read_text())
        self.run_cli("fix.py", "undo-all", "--project", self.P)
        for f in (agents, claude):
            if f.exists():
                self.assertEqual(f.read_text().strip(), "", f"{f.name} left behind")

    def test_apply_twice_adds_the_claude_line_once(self):
        claude = self.proj / "CLAUDE.md"
        self.seed_before()
        _, found = self.propose()
        self.apply(found["A"], "Rule one.")
        self.apply(found["B"], "Rule two.")
        self.assertEqual(claude.read_text().count("@AGENTS.md"), 1)


@unittest.skipIf(MISSING, f"scripts not present yet: {MISSING}")
class NoStrayFiles(CycleBase):
    """Uninstall leaves nothing behind: every file the plugin writes is in the data folder or is AGENTS.md / CLAUDE.md."""

    @staticmethod
    def snapshot(root):
        return {str(p.relative_to(root)) for p in Path(root).rglob("*") if p.is_file()}

    def test_writes_stay_in_known_places(self):
        home_before, proj_before = self.snapshot(self.home), self.snapshot(self.proj)
        self.seed_before()
        self.run_cli("checkup.py", "--json", "--project", self.P)
        self.run_cli("checkup.py", "--history", "--json", "--project", self.P, ok=False)
        _, found = self.propose()
        fid = self.apply(found["A"], "Run Python scripts with uv.")
        self.run_cli("predict.py", "check", "--json", "--project", self.P)
        self.run_cli("fix.py", "remove", fid, "--project", self.P)
        self.apply(found["A"], "Run Python scripts with uv.")
        self.run_cli("fix.py", "undo-all", "--project", self.P)

        self.assertEqual(self.snapshot(self.home), home_before, "files appeared under HOME")
        new_in_project = self.snapshot(self.proj) - proj_before
        self.assertLessEqual(new_in_project, {"AGENTS.md", "CLAUDE.md"}, f"stray project files: {new_in_project}")
        data_files = self.snapshot(self.data)
        self.assertTrue(data_files, "nothing saved in the data folder")
        self.assertEqual([f for f in data_files if f.endswith(".tmp")], [], "temp files left in the data folder")
        for f in data_files:
            self.assertTrue(f.startswith("facts/") or f in ("history.json", "predictions.json") or f.endswith(".json"),
                            f"unexpected data file: {f}")


if __name__ == "__main__":
    unittest.main()
