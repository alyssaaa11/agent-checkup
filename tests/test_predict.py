"""Predictions: chances, the luck test, comparison mistakes, side effects, and a rule that does nothing.
Run: python3 -m unittest discover -s tests"""
from __future__ import annotations

import datetime as dt
import json
import os
import random
import sys
import tempfile
import unittest
tempfile.tempdir = os.path.realpath(tempfile.gettempdir())   # macOS /var -> /private/var: projects are real paths
os.environ.setdefault("AGENT_CHECKUP_PROJECTS", tempfile.mkdtemp(prefix="no-transcripts-"))   # never read real ~/.claude
os.environ["AGENT_CHECKUP_NO_CACHE"] = "1"
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
import core  # noqa: E402
import predict  # noqa: E402

T0 = dt.datetime(2026, 11, 1, 12, 0, tzinfo=dt.timezone.utc)
ERR = "Exit code 1\nModuleNotFoundError: No module named 'PIL'"
CMD = "python3 x.py"
OTHER_CMD, OTHER_ERR = "git push", "Exit code 128\nfatal: not a git repository"


def hours(h):
    return T0 + dt.timedelta(hours=h)


class Base(unittest.TestCase):
    """Fake transcripts in a temp ~/.claude/projects, plus an empty data folder."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        t = Path(self.tmp.name)
        self.proj = str(t / "app")
        os.makedirs(os.path.join(self.proj, ".git"))
        self.transcripts = t / "projects" / "app"
        self.transcripts.mkdir(parents=True)
        self.old_env = {k: os.environ.get(k) for k in ("AGENT_CHECKUP_DATA", "AGENT_CHECKUP_PROJECTS")}
        os.environ["AGENT_CHECKUP_DATA"] = str(t / "data")
        os.environ["AGENT_CHECKUP_PROJECTS"] = str(t / "projects")
        self.sig = core.signature(core.failure_fact("Bash", {"command": CMD}, ERR, ts="x", session="s", cwd=self.proj))
        self.other_sig = core.signature(core.failure_fact("Bash", {"command": OTHER_CMD}, OTHER_ERR, ts="x",
                                                          session="s", cwd=self.proj))
        self.n = 0

    def tearDown(self):
        for k, v in self.old_env.items():
            os.environ.pop(k, None)
            if v is not None:
                os.environ[k] = v
        self.tmp.cleanup()

    def session(self, h, calls=(), tokens=1000, sid=None, cwd=None):
        """One transcript. calls = [(command, error or None)]."""
        self.n += 1
        sid = sid or "s%03d" % self.n
        lines, ts = [], core.iso(hours(h))
        base = {"sessionId": sid, "cwd": cwd or self.proj, "timestamp": ts}
        lines.append({**base, "type": "user", "message": {"role": "user", "content": "do the task"}})
        lines.append({**base, "type": "assistant", "message": {"id": "m" + sid, "role": "assistant", "content": [],
                      "usage": {"input_tokens": tokens, "output_tokens": 0}}})
        for i, (cmd, err) in enumerate(calls):
            tid = "%s-t%d" % (sid, i)
            lines.append({**base, "type": "assistant", "message": {"id": "m%s%d" % (sid, i), "role": "assistant",
                          "content": [{"type": "tool_use", "id": tid, "name": "Bash", "input": {"command": cmd}}]}})
            lines.append({**base, "type": "user", "message": {"role": "user", "content": [
                {"type": "tool_result", "tool_use_id": tid, "is_error": err is not None, "content": err or "ok"}]}})
        (self.transcripts / (sid + ".jsonl")).write_text("\n".join(json.dumps(x) for x in lines) + "\n")
        return sid

    def mistake(self, h, **kw):
        return self.session(h, [(CMD, ERR)], **kw)

    def clean(self, h, **kw):
        return self.session(h, [(CMD, None)], **kw)

    def idle(self, h, **kw):
        return self.session(h, [("ls", None)], **kw)

    def history(self, k=3, n=4):
        """Before the fix: k of n chance sessions had the mistake."""
        for i in range(n):
            (self.mistake if i < k else self.clean)(-48 + i)

    def save(self, fid="fx-1", sigs=None, **kw):
        return predict.save(self.proj, fid, "No PIL", sigs or [self.sig], "use uv", 0, 0, kw.pop("expected", 0.0),
                            now=T0, **kw)

    def get(self, now, fid="fx-1"):
        return [r for r in predict.check(self.proj, now=now) if r["fix_id"] == fid][0]


class BeforeTests(Base):
    def test_before_counts_chances_not_all_sessions(self):
        self.history(3, 4)
        for i in range(10):
            self.idle(-30 + i)          # sessions that never ran the command are not chances
        r = self.save()
        self.assertEqual((r["before_count"], r["before_sessions"], r["before_rate"]), (3, 4, 75.0))

    def test_without_transcripts_falls_back_to_given_numbers(self):
        r = predict.save(self.proj, "fx-1", "t", [self.sig], "r", 6, 3, None, now=T0)
        self.assertEqual((r["before_count"], r["before_sessions"]), (3, 3))
        self.assertEqual(r["expected_rate"], 20.0)


class VerdictTests(Base):
    def test_idle_sessions_after_the_fix_prove_nothing(self):
        self.history()
        self.save()
        for i in range(20):
            self.idle(1 + i)
        r = self.get(hours(24 * 8))
        self.assertEqual((r["status"], r["after_sessions"]), ("pending", 0))
        self.assertIn("no session had a chance", r["note"])

    def test_three_clean_chances_could_still_be_luck(self):
        self.history(3, 4)
        self.save()
        for i in range(3):
            self.clean(1 + i)
        r = self.get(hours(24 * 8))
        self.assertEqual(r["status"], "pending")
        self.assertIn("could still be luck", r["note"])

    def test_enough_clean_chances_is_a_hit_and_final_after_deadline(self):
        self.history(3, 4)
        self.save()
        for i in range(6):
            self.clean(1 + i)
        r = self.get(hours(10))
        self.assertEqual((r["status"], r["final"]), ("hit", False))
        self.assertIn("early result", r["note"])
        self.assertIn("no unfixed mistake kept for comparison", r["note"])
        r = self.get(hours(24 * 8))
        self.assertEqual((r["status"], r["final"]), ("hit", True))
        self.assertLess(r["p"], 0.05)

    def test_two_drop_to_zero_stays_too_early(self):
        self.history(2, 2)
        self.save()
        for i in range(3):
            self.clean(1 + i)
        self.assertEqual(self.get(hours(24 * 8))["status"], "pending")

    def test_mistake_keeps_happening_is_missed(self):
        self.history()
        self.save()
        for i in range(4):
            (self.mistake if i % 2 else self.clean)(1 + i)
        r = self.get(hours(24 * 8))
        self.assertEqual((r["status"], r["final"], r["after_count"], r["after_sessions"]), ("missed", True, 2, 4))

    def test_early_hit_turns_missed_when_mistakes_come_back(self):
        self.history()
        self.save()
        for i in range(6):
            self.clean(1 + i)
        self.assertEqual(self.get(hours(10))["status"], "hit")
        for i in range(8):
            self.mistake(30 + i)
        self.assertEqual(self.get(hours(24 * 8))["status"], "missed")

    def test_sessions_started_before_the_fix_do_not_count_after(self):
        self.history()
        self.save()
        for i in range(6):
            self.clean(-5 + i * 0.5)        # all started before T0
        self.assertEqual(self.get(hours(24 * 8))["after_sessions"], 0)

    def test_other_project_and_other_mistake_do_not_count(self):
        self.history()
        self.save()
        other = os.path.join(self.tmp.name, "other")
        os.makedirs(os.path.join(other, ".git"))
        for i in range(6):
            self.mistake(1 + i, cwd=other)
            self.session(10 + i, [(CMD, None), (OTHER_CMD, OTHER_ERR)])
        r = self.get(hours(24 * 8))
        self.assertEqual((r["after_count"], r["after_sessions"], r["status"]), (0, 6, "hit"))

    def test_removed_stays_removed_and_save_twice_keeps_one(self):
        self.save()
        self.save()
        self.assertEqual(len(predict.check(self.proj, now=T0)), 1)
        self.assertEqual(predict.mark_removed("fx-1")["status"], "removed")
        self.assertEqual(self.get(hours(24 * 8))["status"], "removed")
        self.assertIsNone(predict.mark_removed("fx-1"))
        new = self.save()
        self.assertNotEqual(new["id"], "pr-fx-1")
        self.assertEqual(sorted(r["status"] for r in predict.check(self.proj, now=T0)), ["pending", "removed"])

    def test_cli_list(self):
        self.assertEqual(predict.main(["list", "--json"]), 0)


class ComparisonTests(Base):
    """A mistake left unfixed on purpose: if it drops as much as the fixed one, the rule gets no credit."""

    def setup_both(self, control_drops: bool):
        for i in range(4):
            self.session(-48 + i, [(CMD, ERR if i < 3 else None), (OTHER_CMD, OTHER_ERR if i < 3 else None)])
        self.save()
        predict.hold(self.proj, "fx-ctl", "git outside repo", [self.other_sig], now=T0)
        for i in range(6):
            self.session(1 + i, [(CMD, None), (OTHER_CMD, None if control_drops else OTHER_ERR)])

    def test_comparison_dropped_too_means_unclear(self):
        self.setup_both(control_drops=True)
        r = self.get(hours(24 * 8))
        self.assertEqual(r["status"], "unclear")
        self.assertIn("dropped too", r["note"])
        ctl = self.get(hours(24 * 8), "fx-ctl")
        self.assertEqual((ctl["status"], ctl["dropped"]), ("control", True))

    def test_comparison_steady_confirms_the_hit(self):
        self.setup_both(control_drops=False)
        r = self.get(hours(24 * 8))
        self.assertEqual((r["status"], r["final"]), ("hit", True))
        self.assertIn("did not drop", r["note"])


class SideEffectTests(Base):
    def test_tokens_up_more_than_20_percent_is_unclear(self):
        for i in range(6):
            self.session(-48 + i, [(CMD, ERR if i < 4 else None)], tokens=1000)
        self.save()
        for i in range(6):
            self.clean(1 + i, tokens=2000)
        r = self.get(hours(24 * 8))
        self.assertEqual(r["status"], "unclear")
        self.assertIn("tokens per session rose", r["note"])

    def test_other_failures_up_is_unclear(self):
        for i in range(6):
            self.session(-48 + i, [(CMD, ERR if i < 4 else None)])
        self.save()
        for i in range(6):
            self.session(1 + i, [(CMD, None), (OTHER_CMD, OTHER_ERR), ("make", "Exit code 2\nmake: *** fail")])
        r = self.get(hours(24 * 8))
        self.assertEqual(r["status"], "unclear")
        self.assertIn("other failures", r["note"])


class RuleDoesNothingTests(unittest.TestCase):
    """The grader on made-up data where the rule changes nothing: it must almost never say HIT.
    Each session runs the command (a chance) with probability q, and a chance turns into the mistake with
    probability p, the same before and after the fix. q can change after the fix (the agent moves to other work),
    which is exactly what fooled a per-session count."""

    def false_hits(self, judge, trials=4000, promise=0.2):
        rnd = random.Random(7)
        hits = 0
        for _ in range(trials):
            p = rnd.choice([0.1, 0.2, 0.3, 0.5, 0.7, 0.9])
            q1, q2 = rnd.choice([0.2, 0.5, 1.0]), rnd.choice([0.05, 0.2, 0.5, 1.0])
            s1, s2 = rnd.randint(5, 40), rnd.randint(3, 40)
            n1 = sum(rnd.random() < q1 for _ in range(s1))
            n2 = sum(rnd.random() < q2 for _ in range(s2))
            k1 = sum(rnd.random() < p for _ in range(n1))
            k2 = sum(rnd.random() < p for _ in range(n2))
            if k1 < 3:          # a pattern needs 3 sessions with the mistake before anyone can fix it
                continue
            hits += judge(k1, n1, k2, n2, s1, s2, promise)
        return hits / trials

    @staticmethod
    def new(k1, n1, k2, n2, s1, s2, promise):
        return predict.decide(k1, n1, k2, n2, round(core.per100(k1, n1) * promise, 2), True)[0] == "hit"

    @staticmethod
    def old(k1, n1, k2, n2, s1, s2, promise):
        # v0.1: every session counted, enough sessions, rate at or under the promise, no luck test.
        before = core.per100(k1, s1)
        return s2 >= max(3, min(50, -(-300 // max(1, before)))) and core.per100(k2, s2) <= round(before * promise, 2)

    def test_new_grader_almost_never_credits_a_useless_rule(self):
        for promise in (0.2, 0.5, 1.0):        # an 80% drop, a 50% drop, any drop
            rate = self.false_hits(self.new, promise=promise)
            self.assertLess(rate, 0.03, (promise, rate))

    def test_old_v01_grader_credited_useless_rules_when_work_moved(self):
        old, new = self.false_hits(self.old, promise=0.5), self.false_hits(self.new, promise=0.5)
        self.assertGreater(old, 3 * new, (old, new))


if __name__ == "__main__":
    unittest.main()
