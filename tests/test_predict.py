"""Predictions: hit, missed, pending, and the ways a number could be faked. Run: python3 -m unittest discover -s tests"""
from __future__ import annotations

import datetime as dt
import json
import os
import sys
import tempfile
import unittest
tempfile.tempdir = os.path.realpath(tempfile.gettempdir())   # macOS /var -> /private/var: projects are real paths
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
import core  # noqa: E402
import predict  # noqa: E402

T0 = dt.datetime(2026, 11, 1, 12, 0, tzinfo=dt.timezone.utc)
PROJ = "/work/app"
ERR = "Exit code 1\nModuleNotFoundError: No module named 'PIL'"
OTHER_ERR = "Exit code 1\nfatal: not a git repository"


def hours(h):
    return T0 + dt.timedelta(hours=h)


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        os.environ["AGENT_CHECKUP_DATA"] = self.tmp.name
        probe = core.failure_fact("Bash", {"command": "python3 x.py"}, ERR, ts="x", session="s", cwd=PROJ)
        self.sig = core.signature(probe)
        self.rec = predict.save(PROJ, "fx-1", "No PIL", [self.sig], "use uv", 6, 3, 0.0, now=T0)

    def tearDown(self):
        os.environ.pop("AGENT_CHECKUP_DATA", None)
        self.tmp.cleanup()

    def fact(self, h, session, err=None, cwd=PROJ, event="PostToolUseFailure", interrupt=False, cmd="python3 x.py"):
        ts = core.iso(hours(h))
        if event != "PostToolUseFailure":
            f = {"ts": ts, "event": event, "session": session, "cwd": cwd, "project": core.project_of(cwd)}
        else:
            f = core.failure_fact("Bash", {"command": cmd}, err or ERR, ts=ts, session=session, cwd=cwd,
                                  interrupt=interrupt)
            f["project"] = cwd
        fd = core.facts_dir()
        fd.mkdir(parents=True, exist_ok=True)
        with open(fd / (ts[:10] + ".jsonl"), "a") as fh:
            fh.write(json.dumps(f) + "\n")

    def status(self, now, **kw):
        recs = predict.check(PROJ, now=now, **kw)
        return recs[0]


class PredictTests(Base):
    def test_working_fix_is_hit(self):
        for i, s in enumerate(["a", "b", "c"]):
            self.fact(1 + i, s, event="SessionEnd")
        r = self.status(hours(10))
        self.assertEqual((r["status"], r["after_count"], r["after_sessions"], r["after_rate"]), ("hit", 0, 3, 0.0))

    def test_fix_that_did_not_work_is_missed_after_deadline(self):
        for i, s in enumerate(["a", "b", "c"]):
            self.fact(1 + i, s)
        self.assertEqual(self.status(hours(10))["status"], "pending")  # not yet: deadline not passed, rate too high
        r = self.status(hours(24 * 8))
        self.assertEqual((r["status"], r["after_count"], r["after_rate"]), ("missed", 3, 100.0))

    def test_too_few_sessions_before_deadline_is_pending(self):
        self.fact(1, "a", event="SessionEnd")
        self.fact(2, "b", event="SessionEnd")
        r = self.status(hours(10))
        self.assertEqual(r["status"], "pending")
        self.assertIn("not enough sessions yet (2 of 3)", r["note"])

    def test_one_quiet_session_after_deadline_is_not_proof(self):
        self.fact(1, "a", event="SessionEnd")
        r = self.status(hours(24 * 8))
        self.assertEqual(r["status"], "pending")
        self.assertIn("not enough sessions yet (1 of 3)", r["note"])

    def test_enough_quiet_sessions_after_deadline_is_final_hit(self):
        for i, s in enumerate("abc"):
            self.fact(1 + i, s, event="SessionEnd")
        r = self.status(hours(24 * 8))
        self.assertEqual((r["status"], r["final"]), ("hit", True))

    def test_zero_sessions_after_deadline_never_hit(self):
        r = self.status(hours(24 * 30))
        self.assertEqual(r["status"], "pending")
        self.assertEqual(r["note"], "no sessions since the fix")
        self.assertEqual(r["after_sessions"], 0)
        self.assertIsNone(r["after_rate"])

    def test_other_project_does_not_count(self):
        for i, s in enumerate(["a", "b", "c"]):
            self.fact(1 + i, s, cwd="/work/other")
        r = self.status(hours(24 * 8))
        self.assertEqual((r["status"], r["after_sessions"]), ("pending", 0))

    def test_other_signature_not_counted_as_failure_but_counts_as_session(self):
        for i, s in enumerate(["a", "b", "c"]):
            self.fact(1 + i, s, err=OTHER_ERR, cmd="git status")
        r = self.status(hours(10))
        self.assertEqual((r["status"], r["after_count"], r["after_sessions"]), ("hit", 0, 3))

    def test_facts_before_created_do_not_count(self):
        for i, s in enumerate(["a", "b", "c"]):
            self.fact(-5 - i, s)  # old mistakes: neither failures nor sessions after the fix
        r = self.status(hours(24 * 8))
        self.assertEqual((r["status"], r["after_count"], r["after_sessions"]), ("pending", 0, 0))

    def test_noise_does_not_count(self):
        for i, s in enumerate(["a", "b", "c"]):
            self.fact(1 + i, s, interrupt=True)
        r = self.status(hours(10))
        self.assertEqual((r["status"], r["after_count"]), ("hit", 0))

    def test_removed_stays_removed(self):
        self.assertEqual(predict.mark_removed("fx-1")["status"], "removed")
        for i, s in enumerate(["a", "b", "c"]):
            self.fact(1 + i, s, event="SessionEnd")
        self.assertEqual(self.status(hours(24 * 8))["status"], "removed")
        self.assertIsNone(predict.mark_removed("fx-1"))
        self.assertIsNone(predict.mark_removed("fx-nope"))

    def test_save_twice_same_fix_one_record_and_removed_kept(self):
        predict.save(PROJ, "fx-1", "No PIL v2", [self.sig], "use uv", 6, 3, 0.0, now=T0)
        recs = predict.check(PROJ, now=T0)
        self.assertEqual(len(recs), 1)
        self.assertEqual(recs[0]["title"], "No PIL v2")
        predict.mark_removed("fx-1")
        new = predict.save(PROJ, "fx-1", "again", [self.sig], "r", 6, 3, 0.0, now=T0)
        recs = predict.check(PROJ, now=T0)
        self.assertEqual(sorted(r["status"] for r in recs), ["pending", "removed"])
        self.assertEqual(len({r["id"] for r in recs}), 2)
        self.assertNotEqual(new["id"], "pr-fx-1")

    def test_statuses_persist_to_disk(self):
        for i, s in enumerate(["a", "b", "c"]):
            self.fact(1 + i, s, event="SessionEnd")
        predict.check(PROJ, now=hours(10))
        on_disk = json.loads((Path(self.tmp.name) / "predictions.json").read_text())["predictions"]
        self.assertEqual(on_disk[0]["status"], "hit")
        self.assertEqual(on_disk[0]["checked"], core.iso(hours(10)))
        self.assertEqual(on_disk[0]["before_rate"], 200.0)

    def test_cli_list(self):
        self.assertEqual(predict.main(["list", "--json"]), 0)


class CriticFixTests(Base):
    def test_early_hit_turns_missed_when_failures_come_back(self):
        for i, s in enumerate(["a", "b", "c"]):
            self.fact(1 + i, s, event="SessionEnd")
        r = self.status(hours(5))
        self.assertEqual((r["status"], r["final"]), ("hit", False))
        self.assertIn("early", r["note"])
        for i, s in enumerate(["d", "e", "f"]):
            self.fact(30 + i, s)
        r = self.status(hours(24 * 8))
        self.assertEqual((r["status"], r["final"]), ("missed", True))

    def test_hit_after_deadline_is_final(self):
        for i, s in enumerate(["a", "b", "c"]):
            self.fact(1 + i, s, event="SessionEnd")
        self.assertTrue(self.status(hours(24 * 8))["final"])
        self.fact(24 * 9, "z")
        self.assertEqual(self.status(hours(24 * 10))["status"], "hit")

    def test_facts_without_session_ids_never_make_a_hit(self):
        for h in (1, 2, 3):
            self.fact(h, None, event="SessionEnd")
        r = self.status(hours(24 * 8))
        self.assertEqual((r["status"], r["after_sessions"]), ("pending", 0))


class EvidenceTests(Base):
    def test_low_old_rate_needs_more_sessions(self):
        rec = predict.save(PROJ, "fx-low", "rare", [self.sig], "r", 1, 10, 0.0, now=T0)   # 10 per 100 before
        self.assertEqual(predict.needed_sessions(rec), 30)
        for i in range(5):
            self.fact(1 + i, "q%d" % i, event="SessionEnd")
        r = [x for x in predict.check(PROJ, now=hours(24 * 8)) if x["fix_id"] == "fx-low"][0]
        self.assertEqual(r["status"], "pending")
        self.assertIn("(5 of 30)", r["note"])


if __name__ == "__main__":
    unittest.main()
