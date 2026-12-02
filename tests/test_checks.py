"""Checks: the hook that stops a known bad call once, testing a pattern on the past, fix.py check commands, the rule
cap, and grading checks like rules. Run: python3 -m unittest discover -s tests"""
from __future__ import annotations

import datetime as dt
import json
import os
import subprocess
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_predict import Base, CMD, ERR, hours  # noqa: E402  (fake transcripts + data folder)
import agents_md  # noqa: E402
import checks  # noqa: E402
import core  # noqa: E402
import fix  # noqa: E402
import predict  # noqa: E402

PATTERN = r"^python3 x\.py"


class CheckBase(Base):
    def hook(self, payload):
        r = subprocess.run([sys.executable, str(ROOT / "scripts" / "guard.py")], input=json.dumps(payload),
                           capture_output=True, text=True, env=dict(os.environ))
        return r.returncode, r.stdout

    def add(self, pattern=PATTERN, hint="Run it with uv: uv run --with pillow python3 x.py"):
        return checks.add(self.proj, fix.fix_id_for(self.proj, self.sig), self.sig, pattern, hint)

    def stopped(self, h, fid, **kw):
        """A session whose call our check stopped, as the transcript shows it."""
        return self.session(h, [(CMD, checks.reason(fid, "Run it with uv."))], **kw)

    def fired(self):
        return [f for f in core.load_facts() if f.get("event") == "CheckFired"]


class EvaluateTests(CheckBase):
    def fails(self, cmds):
        return [core.failure_fact("Bash", {"command": c}, ERR, ts="x", session="s%d" % i, cwd=self.proj)
                for i, c in enumerate(cmds)]

    def test_good_pattern(self):
        e = checks.evaluate(PATTERN, self.sig, self.fails([CMD] * 4), [(CMD, True)] * 4 + [("ls", False)] * 20)
        self.assertTrue(e["ok"])
        self.assertEqual((e["caught"], e["mistakes"], e["share"], e["would_stop_working_calls"]), (4, 4, 1.0, 0))

    def test_misses_too_many_mistakes(self):
        e = checks.evaluate(r"^python3 x\.py --fast", self.sig, self.fails([CMD, CMD, CMD + " --fast"]), [])
        self.assertFalse(e["ok"])
        self.assertIn("catches only 1 of 3", e["why_not"])
        self.assertEqual(len(e["missed_examples"]), 2)

    def test_would_stop_working_calls(self):
        e = checks.evaluate(r"^python3", self.sig, self.fails([CMD] * 3), [(CMD, True)] * 3 + [("python3 ok.py", False)] * 2)
        self.assertFalse(e["ok"])
        self.assertEqual(e["would_stop_working_calls"], 2)
        self.assertIn("would also have stopped 2 calls that worked", e["why_not"])

    def test_bad_patterns(self):
        for bad in ("", "(", "x" * 301):
            with self.assertRaises(ValueError):
                checks.compile_pattern(bad)


class HookTests(CheckBase):
    def payload(self, cmd=CMD, session="live1", tool="Bash", cwd=None, tid="t1"):
        return {"hook_event_name": "PreToolUse", "tool_name": tool, "tool_input": {"command": cmd},
                "cwd": cwd or self.proj, "session_id": session, "tool_use_id": tid}

    def test_stops_once_then_lets_the_same_call_run(self):
        rec = self.add()
        code, out = self.hook(self.payload())
        self.assertEqual(code, 0)
        o = json.loads(out)["hookSpecificOutput"]
        self.assertEqual((o["hookEventName"], o["permissionDecision"]), ("PreToolUse", "deny"))
        self.assertIn("[agent-checkup check %s]" % rec["fix_id"], o["permissionDecisionReason"])
        self.assertIn("uv run", o["permissionDecisionReason"])
        code, out = self.hook(self.payload(tid="t2"))          # sent again unchanged: it runs
        self.assertEqual((code, out), (0, ""))
        self.assertEqual([f["repeat"] for f in self.fired()], [False, True])
        code, out = self.hook(self.payload(session="live2", tid="t3"))   # a new session is stopped again
        self.assertIn("deny", out)

    def test_leaves_other_calls_alone(self):
        self.add()
        other = os.path.join(self.tmp.name, "other")
        os.makedirs(os.path.join(other, ".git"))
        for p in (self.payload(cmd="python3 y.py"), self.payload(tool="Read"), self.payload(cwd=other)):
            self.assertEqual(self.hook(p), (0, ""))
        self.assertEqual(self.fired(), [])

    def test_no_checks_and_bad_input_never_stop(self):
        self.assertEqual(self.hook(self.payload()), (0, ""))
        r = subprocess.run([sys.executable, str(ROOT / "scripts" / "guard.py")], input="not json", capture_output=True,
                           text=True, env=dict(os.environ))
        self.assertEqual((r.returncode, r.stdout), (0, ""))
        self.add()
        checks._store(checks.load() + [{"fix_id": "fx-00000000", "project": self.proj, "tool": "Bash", "pattern": "("}])
        self.assertIn("deny", self.hook(self.payload())[1])    # a broken pattern is skipped, the good one still works

    def test_stopped_call_is_not_a_failure(self):
        f = core.failure_fact("Bash", {"command": CMD}, checks.reason("fx-12345678", "hint"), ts="x", session="s",
                              cwd=self.proj)
        self.assertEqual(core.noise_reason(f), core.CAUGHT_BY_CHECK)
        self.assertEqual(core.real_failures([f]), [])


class FixCommandTests(CheckBase):
    def seed(self):
        for i in range(4):
            self.mistake(-48 + i)
        self.clean(-40)
        self.idle(-39)

    def test_test_check_reads_past_calls(self):
        self.seed()
        t = fix.test_check(self.proj, self.sig, PATTERN, use_history=True)
        self.assertEqual(t["mistakes"], 4)
        self.assertEqual(t["would_stop_working_calls"], 1)   # the clean run of the same command
        self.assertEqual(t["past_calls_checked"], 6)
        self.assertFalse(t["ok"])                            # 1 of 5 stops would be wrong: more than 1 in 10

    def test_error_shown_in_output_counts_as_the_mistake(self):
        for i in range(3):
            self.mistake(-48 + i)
        self.session(-40, [(CMD + " ; echo done", "x")])                      # keeps the same tool_use shape
        quiet = "ModuleNotFoundError: No module named 'PIL'\ndone"            # the error printed, exit 0
        sid = self.session(-39, [(CMD + " ; echo done", None)])
        path = self.transcripts / (sid + ".jsonl")
        path.write_text(path.read_text().replace('"content": "ok"', '"content": ' + json.dumps(quiet)))
        t = fix.test_check(self.proj, self.sig, PATTERN, use_history=True)
        self.assertEqual(t["would_stop_working_calls"], 0)

    def test_apply_check_writes_no_agents_md_and_saves_promise(self):
        self.seed()
        for i in range(6):
            self.mistake(-30 + i)       # 10 mistakes, 1 working call: a stop is wrong 1 time in 11
        out = fix.apply_check(self.proj, self.sig, PATTERN, "Use uv.", use_history=True)
        self.assertEqual(out["kind"], "check")
        self.assertFalse(os.path.exists(agents_md.agents_path(self.proj)))
        self.assertFalse(os.path.exists(agents_md.claude_path(self.proj)))
        self.assertEqual([c["fix_id"] for c in checks.for_project(self.proj)], [out["fix_id"]])
        self.assertEqual(out["prediction"]["kind"], "check")
        self.assertEqual(out["prediction"]["status"], "pending")
        p = fix.propose(self.proj, use_history=True)
        self.assertEqual(p["proposals"], [])                 # a mistake with a check is not proposed again
        self.assertEqual(p["active_checks"], [out["fix_id"]])
        with self.assertRaises(fix.FixError):
            fix.apply(self.proj, self.sig, "a rule too", use_history=True)
        r = fix.remove(self.proj, out["fix_id"])
        self.assertEqual(r["kind"], "check")
        self.assertEqual(checks.for_project(self.proj), [])

    def test_unreliable_check_is_refused(self):
        self.seed()
        with self.assertRaises(fix.FixError) as e:
            fix.apply_check(self.proj, self.sig, r"^python3", "Use uv.", use_history=True)
        self.assertIn("Use a rule instead", str(e.exception))
        self.assertEqual(checks.load(), [])

    def test_undo_all_removes_checks_too(self):
        self.seed()
        for i in range(6):
            self.mistake(-30 + i)
        fid = fix.apply_check(self.proj, self.sig, PATTERN, "Use uv.", use_history=True)["fix_id"]
        res = fix.undo_all(self.proj)
        self.assertEqual(res["removed_checks"], [fid])
        self.assertEqual(checks.load(), [])

    def test_rule_cap(self):
        self.seed()
        for i in range(fix.RULE_CAP):
            agents_md.add_block(self.proj, "fx-%08d" % i, "rule %d" % i, "meta")
        with self.assertRaises(fix.FixError) as e:
            fix.apply(self.proj, self.sig, "one rule too many", use_history=True)
        self.assertIn("12 Agent Checkup rules", str(e.exception))
        self.assertEqual(fix.propose(self.proj, use_history=True)["rules_left"], 0)

    def test_cli_check_round_trip(self):
        self.seed()
        for i in range(6):
            self.mistake(-30 + i)
        env = dict(os.environ)
        run = lambda *a: subprocess.run([sys.executable, str(ROOT / "scripts" / "fix.py"), *a, "--project", self.proj,
                                         "--json", "--history"], capture_output=True, text=True, env=env)
        r = run("test-check", "--signature", self.sig, "--pattern", PATTERN)
        self.assertEqual(r.returncode, 0, r.stdout)
        self.assertTrue(json.loads(r.stdout)["ok"])
        r = run("apply", "--kind", "check", "--signature", self.sig, "--pattern", PATTERN)
        self.assertEqual((r.returncode, json.loads(r.stdout)["error"]), (1, "the hint is empty"))
        r = run("apply", "--kind", "check", "--signature", self.sig, "--pattern", PATTERN, "--hint", "Use uv.")
        self.assertEqual(r.returncode, 0, r.stdout)


class GradeTests(CheckBase):
    def save_check(self, fid):
        return predict.save(self.proj, fid, "No PIL", [self.sig], "check", 0, 0, days=7, now=hours(0), kind="check")

    def test_check_that_stops_the_mistake_is_a_hit(self):
        self.history(k=4, n=4)
        fid = fix.fix_id_for(self.proj, self.sig)
        self.save_check(fid)
        for h in (2, 4, 6, 8):
            self.stopped(h, fid)
        r = [x for x in predict.check(self.proj, now=hours(24 * 8)) if x["fix_id"] == fid][0]
        self.assertEqual((r["status"], r["stops"], r["after_count"], r["after_sessions"]), ("hit", 4, 0, 4))
        self.assertTrue(r["final"])

    def test_stops_that_were_not_needed_make_it_unclear(self):
        self.history(k=4, n=4)
        fid = fix.fix_id_for(self.proj, self.sig)
        self.save_check(fid)
        for i, h in enumerate((2, 4, 6, 8)):
            sid = self.stopped(h, fid)
            core.append_fact({"ts": core.iso(hours(h)), "event": "CheckFired", "fix_id": fid, "session": sid,
                              "cwd": self.proj, "project": self.proj, "tool": "Bash", "tool_use_id": "rep%d" % i,
                              "command": CMD, "repeat": True})        # sent again, ran, and no failure came back
        r = [x for x in predict.check(self.proj, now=hours(24 * 8)) if x["fix_id"] == fid][0]
        self.assertEqual((r["status"], r["repeats"], r["wrong_stops"]), ("unclear", 4, 4))
        self.assertIn("calls that then worked", r["note"])

    def test_repeat_that_fails_counts_as_a_mistake_not_a_wrong_stop(self):
        self.history(k=4, n=4)
        fid = fix.fix_id_for(self.proj, self.sig)
        self.save_check(fid)
        sid = self.stopped(2, fid)
        core.append_fact({"ts": core.iso(hours(2)), "event": "CheckFired", "fix_id": fid, "session": sid,
                          "cwd": self.proj, "project": self.proj, "tool": "Bash", "tool_use_id": "rep", "command": CMD,
                          "repeat": True})
        f = core.failure_fact("Bash", {"command": CMD}, ERR, ts=core.iso(hours(2)), session=sid, cwd=self.proj,
                              tool_use_id="rep")
        core.append_fact(f)
        r = [x for x in predict.check(self.proj, now=hours(24 * 8)) if x["fix_id"] == fid][0]
        self.assertEqual((r["repeats"], r["wrong_stops"], r["after_count"]), (1, 0, 1))

    def test_check_that_never_fires_can_retire(self):
        self.history(k=4, n=4)
        fid = fix.fix_id_for(self.proj, self.sig)
        self.save_check(fid)
        for h in range(1, predict.RETIRE_CHANCES + 1):
            self.clean(h)
        r = [x for x in predict.check(self.proj, now=hours(24 * 8)) if x["fix_id"] == fid][0]
        self.assertTrue(r["retire"])
        self.assertIn("never fired", r["note"])


if __name__ == "__main__":
    unittest.main()
