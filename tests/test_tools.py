"""tools/: label sample + replay harness, with a fake claude binary (no money spent).
Run: /usr/bin/python3 -m unittest discover -s tests"""
from __future__ import annotations

import csv
import json
import os
import subprocess
import sys
import tempfile
import unittest
tempfile.tempdir = os.path.realpath(tempfile.gettempdir())   # macOS /var -> /private/var: projects are real paths
os.environ.setdefault("AGENT_CHECKUP_PROJECTS", tempfile.mkdtemp(prefix="no-transcripts-"))
os.environ["AGENT_CHECKUP_NO_CACHE"] = "1"
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
sys.path.insert(0, str(ROOT / "tools"))
import label_sample  # noqa: E402
import make_scenarios  # noqa: E402
import replay  # noqa: E402

FAKE_SK = "sk" + "-" + "abcdefghijklmnop1234"
RULE = "Always use uv run for python scripts."

FAKE_CLAUDE = '''#!/usr/bin/python3
import json, os, sys
rule_present = False
try:
    rule_present = "Always use uv run" in open("AGENTS.md").read()
except OSError:
    pass
bad = os.environ.get("FAKE_MODE", "rule") == "always" or not rule_present
if os.environ.get("FAKE_MODE") == "never":
    bad = False
def out(o):
    print(json.dumps(o), flush=True)
out({"type": "system", "subtype": "init"})
out({"type": "assistant", "message": {"usage": {"input_tokens": 10, "output_tokens": 5},
     "content": [{"type": "tool_use", "id": "t1", "name": "Bash", "input": {"command": "python3 job.py"}}]}})
if bad:
    out({"type": "user", "message": {"content": [{"type": "tool_result", "tool_use_id": "t1", "is_error": True,
         "content": "Exit code 1\\nModuleNotFoundError: No module named 'PIL'"}]}})
else:
    out({"type": "user", "message": {"content": [{"type": "tool_result", "tool_use_id": "t1", "content": "ok"}]}})
out({"type": "result", "subtype": "success", "is_error": False, "duration_ms": 1500,
     "usage": {"input_tokens": 100, "output_tokens": 50}})
'''


def git(args, cwd):
    return subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@example.invalid", *args], cwd=str(cwd),
                          check=True, capture_output=True, text=True).stdout


def tree(root: Path) -> dict:
    out = {}
    for p in sorted(root.rglob("*")):
        if ".git" in p.parts or not p.is_file():
            continue
        out[str(p.relative_to(root))] = p.read_bytes()
    return out


class StatsTests(unittest.TestCase):
    def test_fisher_known_values(self):
        # 3/3 vs 0/3: 1 of C(6,3)=20 tables
        self.assertAlmostEqual(replay.fisher_one_sided(3, 3, 0, 3), 1 / 20)
        self.assertAlmostEqual(replay.fisher_one_sided(4, 4, 0, 4), 1 / 70)
        self.assertAlmostEqual(replay.fisher_one_sided(2, 3, 1, 3), 0.5)
        self.assertAlmostEqual(replay.fisher_one_sided(0, 3, 0, 3), 1.0)
        self.assertAlmostEqual(replay.fisher_one_sided(0, 3, 3, 3), 1.0)

    def test_verdicts(self):
        self.assertEqual(replay.verdict(4, 4, 0, 4)[0], "rule changed behavior")
        self.assertIn("can't test the rule", replay.verdict(0, 4, 0, 4)[0])
        self.assertIn("not enough runs", replay.verdict(3, 3, 0, 3)[0])
        self.assertEqual(replay.verdict(2, 4, 2, 4)[0], "no difference")
        self.assertEqual(replay.verdict(1, 4, 3, 4)[0], "no difference")


class ReplayTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        t = Path(os.path.realpath(self.tmp.name))
        self.t = t
        self.repo = t / "repo"
        self.repo.mkdir()
        git(["init", "-q"], self.repo)
        (self.repo / "job.py").write_text("print('hi')\n")
        (self.repo / "AGENTS.md").write_text("# Mine\n\nBe nice.\n")
        git(["add", "-A"], self.repo)
        git(["commit", "-q", "-m", "first"], self.repo)
        (self.repo / "later.txt").write_text("after ref\n")
        git(["add", "-A"], self.repo)
        git(["commit", "-q", "-m", "second"], self.repo)
        self.first = git(["rev-parse", "HEAD~1"], self.repo).strip()
        self.fake = t / "claude"
        self.fake.write_text(FAKE_CLAUDE)
        self.fake.chmod(0o755)
        self.work = t / "work"
        self.scenario = {"name": "pil", "repo": str(self.repo), "ref": self.first, "task": "run job.py",
                         "rule": RULE, "signature_regex": r"No module named 'PIL'", "runs": 4, "max_turns": 5,
                         "allowed_tools": ["Bash"]}
        self.sfile = t / "s.json"
        self.sfile.write_text(json.dumps(self.scenario))

    def tearDown(self):
        self.tmp.cleanup()

    def go(self, mode="rule", *extra):
        env = dict(os.environ, FAKE_MODE=mode, AGENT_CHECKUP_DATA=str(self.t / "realdata"))
        r = subprocess.run([sys.executable, str(ROOT / "tools" / "replay.py"), str(self.sfile), "--work", str(self.work),
                            "--claude-bin", str(self.fake), *extra], capture_output=True, text=True, env=env, timeout=120)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        recs = [json.loads(l) for l in (self.work / "results.jsonl").read_text().splitlines()]
        return r.stdout, recs

    def test_rule_changes_behavior_and_arms_differ_only_by_rule(self):
        before = tree(self.repo)
        head = git(["rev-parse", "HEAD"], self.repo)
        out, recs = self.go("rule")
        self.assertEqual([f"{r['arm']}{r['run']}" for r in recs], ["A1", "B1", "A2", "B2", "A3", "B3", "A4", "B4"])
        self.assertEqual([r["mistake"] for r in recs if r["arm"] == "A"], [True] * 4)
        self.assertEqual([r["mistake"] for r in recs if r["arm"] == "B"], [False] * 4)
        self.assertIn("rule changed behavior", out)
        self.assertIn("p = 0.0143", out)
        self.assertIn("mistake in 4/4", out)
        # arms differ only by the rule block and the @AGENTS.md line
        a, b = Path(recs[0]["workdir"]), Path(recs[1]["workdir"])
        ta, tb = tree(a), tree(b)
        self.assertNotIn("later.txt", ta)                      # checked out at ref
        diff = sorted(k for k in set(ta) | set(tb) if ta.get(k) != tb.get(k))
        self.assertEqual(diff, ["AGENTS.md", "CLAUDE.md"])
        self.assertIn(RULE, tb["AGENTS.md"].decode())
        self.assertNotIn(RULE, ta["AGENTS.md"].decode())
        self.assertIn(b"Be nice.", tb["AGENTS.md"])
        self.assertEqual(tb["CLAUDE.md"].decode().strip(), "@AGENTS.md")
        # identical neutral commit messages, no remote back to the source
        self.assertEqual(git(["log", "-1", "--format=%s"], a), git(["log", "-1", "--format=%s"], b))
        self.assertEqual(git(["remote"], b).strip(), "")
        # source repo untouched, and the plugin's real data dir never written
        self.assertEqual(tree(self.repo), before)
        self.assertEqual(git(["rev-parse", "HEAD"], self.repo), head)
        self.assertEqual(git(["status", "--porcelain"], self.repo), "")
        self.assertFalse((self.t / "realdata").exists())

    def test_no_reproduction(self):
        out, recs = self.go("never")
        self.assertIn("can't test the rule", out)

    def test_no_difference(self):
        out, recs = self.go("always")
        self.assertIn("no difference", out)

    def test_too_few_runs_says_so(self):
        out, _ = self.go("rule", "--runs", "3")
        self.assertIn("not enough runs", out)

    def test_plain_folder_and_dry_run(self):
        plain = self.t / "plain"
        plain.mkdir()
        (plain / "job.py").write_text("x\n")
        sc = dict(self.scenario, repo=str(plain), ref=None)
        self.sfile.write_text(json.dumps(sc))
        out, recs = self.go("rule", "--runs", "1")
        self.assertTrue(recs[0]["mistake"] and not recs[1]["mistake"])
        self.assertEqual(sorted(os.listdir(plain)), ["job.py"])
        w2 = self.t / "w2"
        r = subprocess.run([sys.executable, str(ROOT / "tools" / "replay.py"), str(self.sfile), "--work", str(w2),
                            "--dry-run"], capture_output=True, text=True)
        self.assertEqual(r.returncode, 0)
        self.assertIn("A1 B1 A2 B2", r.stdout)
        self.assertFalse(list(w2.glob("*-*")))

    def test_parse_stream_counts_and_tokens(self):
        lines = [json.dumps({"type": "assistant", "message": {"usage": {"input_tokens": 3, "output_tokens": 4}, "content": [
                    {"type": "tool_use", "id": "x", "name": "Bash", "input": {"command": "npm test " + FAKE_SK}}]}}),
                 "not json",
                 json.dumps({"type": "user", "message": {"content": [{"type": "tool_result", "tool_use_id": "x",
                             "is_error": True, "content": [{"type": "text", "text": "boom"}]}]}})]
        r = replay.parse_stream(lines, "boom")
        self.assertTrue(r["mistake"])
        self.assertEqual(r["failed_calls"], 1)
        self.assertEqual(r["tokens"], 7)
        self.assertEqual(r["result"], "no result")
        self.assertNotIn(FAKE_SK, json.dumps(r))
        self.assertFalse(replay.parse_stream(lines, "other")["mistake"])

    def test_review_marker_refused(self):
        self.sfile.write_text(json.dumps(dict(self.scenario, task="REVIEW before running: x")))
        with self.assertRaises(ValueError):
            replay.load_scenario(str(self.sfile))


def tline(kind, sid, cwd, ts, **kw):
    if kind == "use":
        return {"type": "assistant", "sessionId": sid, "cwd": cwd, "timestamp": ts,
                "message": {"content": [{"type": "tool_use", "id": kw["id"], "name": "Bash", "input": {"command": kw["cmd"]}}]}}
    if kind == "res":
        return {"type": "user", "sessionId": sid, "cwd": cwd, "timestamp": ts, "message": {"content": [
            {"type": "tool_result", "tool_use_id": kw["id"], "is_error": True, "content": kw["err"]}]}}
    return {"type": "user", "sessionId": sid, "cwd": cwd, "timestamp": ts, "message": {"content": kw["text"]}}


class LabelTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.t = Path(os.path.realpath(self.tmp.name))
        self.root = self.t / "projects"
        (self.root / "p").mkdir(parents=True)
        self.projs = []
        for name in ("alpha", "beta"):
            d = self.t / name
            (d / ".git").mkdir(parents=True)
            self.projs.append(d)
        n = 0
        for d in self.projs:
            lines = []
            for s in range(4):
                sid = "%s-s%d" % (d.name, s)
                ts = "2026-11-0%dT10:00:00Z" % (s + 1)
                lines.append(tline("user", sid, str(d), ts, text="please build the %s thing" % d.name))
                for kind, err in (("a", "Exit code 1\nModuleNotFoundError: No module named 'PIL'"),
                                  ("b", "Exit code 2\nerror: token=%s rejected" % FAKE_SK)):
                    if kind == "b" and s > 1:
                        continue   # second pattern only in 2 sessions
                    n += 1
                    lines.append(tline("use", sid, str(d), ts, id="i%d" % n, cmd="run-%s --key %s" % (kind, FAKE_SK)))
                    lines.append(tline("res", sid, str(d), ts, id="i%d" % n, err=err))
            (self.root / "p" / (d.name + ".jsonl")).write_text("\n".join(json.dumps(l) for l in lines) + "\n")

    def tearDown(self):
        self.tmp.cleanup()

    def test_sample_is_redacted_blank_and_stratified(self):
        out = self.t / "out"
        info = label_sample.build(self.root, 3, 1, out)
        self.assertGreaterEqual(info["patterns"], 4)
        self.assertEqual(info["sampled"], 3)
        self.assertEqual(info["projects_in_sample"], 2)
        text = (out / "labels.csv").read_text() + (out / "labels.md").read_text()
        self.assertNotIn(FAKE_SK, text)
        self.assertNotIn(str(self.projs[0]), text)             # basename only
        rows = list(csv.DictReader(open(out / "labels.csv", newline="")))
        self.assertEqual(list(rows[0].keys()), label_sample.COLUMNS)
        self.assertTrue(all(r["label"] == "" and r["note"] == "" for r in rows))
        self.assertEqual({r["project"] for r in rows} <= {"alpha", "beta"}, True)
        info2 = label_sample.build(self.root, 3, 1, self.t / "out2")
        self.assertEqual((out / "labels.csv").read_text(), (self.t / "out2" / "labels.csv").read_text())

    def test_row_redacts_even_unredacted_input(self):
        pat = {"project_path": "/x/proj", "signature": "Bash|run|token=" + FAKE_SK, "count": 3, "sessions": 2,
               "examples": [{"command": "run --key=" + FAKE_SK + " --password=hunter22x", "error": "boom\n" + FAKE_SK},
                            {"command": "curl -H 'Authorization: Bearer " + FAKE_SK + "'", "error": "token=" + FAKE_SK}]}
        row = label_sample.row_for(1, pat)
        self.assertNotIn(FAKE_SK, json.dumps(row))
        self.assertNotIn("hunter22x", json.dumps(row))
        self.assertEqual(row["project"], "proj")

    def test_score_math(self):
        rows = ([{"sessions": "4", "label": "real"}] * 3 + [{"sessions": "3", "label": "noise"}] +
                [{"sessions": "2", "label": "real"}] + [{"sessions": "2", "label": "noise"}] * 3 +
                [{"sessions": "2", "label": "unsure"}, {"sessions": "5", "label": ""}])
        s = label_sample.score_rows(rows)
        self.assertEqual((s["all"]["real"], s["all"]["noise"], s["all"]["unsure"], s["all"]["unlabelled"]), (4, 4, 1, 1))
        self.assertAlmostEqual(s["all"]["share_real"], 0.5)
        self.assertAlmostEqual(s["sessions>=3"]["share_real"], 0.75)
        self.assertAlmostEqual(s["sessions==2"]["share_real"], 0.25)
        p = self.t / "l.csv"
        with open(p, "w", newline="") as fh:
            w = csv.DictWriter(fh, fieldnames=["id", "sessions", "label"], extrasaction="ignore")
            w.writeheader()
            w.writerows(rows)
        r = subprocess.run([sys.executable, str(ROOT / "tools" / "label_sample.py"), "score", str(p)],
                           capture_output=True, text=True)
        self.assertIn("50% real", r.stdout)
        self.assertIn("75% real", r.stdout)
        self.assertIn("25% real", r.stdout)

    def test_make_scenarios_drafts(self):
        files = make_scenarios.build(self.root, 2, self.t / "sc")
        self.assertEqual(len(files), 2)
        sc = json.loads(Path(files[0]).read_text())
        self.assertTrue(sc["task"].startswith("REVIEW before running"))
        self.assertIn("please build the", sc["task"])
        self.assertIn(sc["repo"], [str(p) for p in self.projs])
        self.assertNotIn(FAKE_SK, Path(files[0]).read_text())
        with self.assertRaises(ValueError):
            replay.load_scenario(files[0])


if __name__ == "__main__":
    unittest.main()


class LabelErrorLineTests(unittest.TestCase):
    def test_label_sheet_shows_the_error_not_exit_code(self):
        import label_sample
        self.assertEqual(label_sample.first_line("Exit code 1\n## notes\n(eval):1: ===== not found"), "(eval):1: ===== not found")
