"""Core: redaction, labels, patterns and the capture hook. Run: python3 -m unittest discover -s tests"""
from __future__ import annotations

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
sys.path.insert(0, str(ROOT / "scripts"))
import core  # noqa: E402

# Fake secrets are built from pieces, so this file holds no secret-shaped literal for scanners to flag.
FAKE_SK = "sk" + "-" + "abcdefghijklmnop1234"
FAKE_GH = "gh" + "p_" + "A1b2C3d4E5f6G7h8I9j0K1l2"
FAKE_PW = "Ty7mQ" + "x9Lp2"


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        os.environ["AGENT_CHECKUP_DATA"] = self.tmp.name

    def tearDown(self):
        os.environ.pop("AGENT_CHECKUP_DATA", None)
        self.tmp.cleanup()


class RedactTests(unittest.TestCase):
    def assertHidden(self, text, secret):
        out = core.redact(text)
        self.assertNotIn(secret, out, out)
        self.assertIn("[redacted]", out)

    def test_token_shapes(self):
        self.assertHidden("key " + FAKE_SK + " end", FAKE_SK)
        self.assertHidden("push with " + FAKE_GH, FAKE_GH)

    def test_named_values_including_space_and_quotes(self):
        self.assertHidden("API key: " + FAKE_PW, FAKE_PW)            # "API key" with a space is a key
        self.assertHidden("api_key=" + FAKE_PW, FAKE_PW)
        self.assertHidden('{"pass' + 'word": "ab\\"cd' + FAKE_PW + '"}', FAKE_PW)   # escaped quote inside the value
        self.assertHidden("Authorization: Bearer " + FAKE_PW + "abc", FAKE_PW)
        self.assertHidden('"Authorization": "Bearer ' + FAKE_PW + '"', FAKE_PW)

    def test_plain_text_untouched(self):
        for t in ["Exit code 1\nls: x: No such file or directory", "fatal: not a git repository", "task-fine-tune done",
                  "the token budget is fine"]:
            self.assertEqual(core.redact(t), t)


class LabelTests(unittest.TestCase):
    def test_traceback_labelled_by_final_exception(self):
        tb = "Exit code 1\nTraceback (most recent call last):\n  File \"x.py\", line 1\nModuleNotFoundError: No module named 'PIL'"
        self.assertEqual(core.error_line(tb), "ModuleNotFoundError: No module named 'PIL'")

    def test_same_mistake_same_signature(self):
        a = {"tool": "Bash", "command": "npm test", "error": "Exit code 1\nError: Cannot find module 'express' at /a/b/c.js:12"}
        b = {"tool": "Bash", "command": "cd /x && npm test", "error": "Exit code 1\nError: Cannot find module 'react' at /d/e.js:9"}
        self.assertEqual(core.signature(a), core.signature(b))
        self.assertEqual(core.signature(a), "Bash|npm test|error: cannot find module <s> at <path>:<n>")


class PatternTests(unittest.TestCase):
    def f(self, session, err="Exit code 1\nError: Cannot find module 'x'", cmd="npm test", **kw):
        return {"event": "PostToolUseFailure", "tool": "Bash", "command": cmd, "error": err, "exit_code": 1,
                "session": session, "ts": "2026-11-27T10:00:00+00:00", "project": "/p", **kw}

    def test_repeat_across_sessions_is_a_pattern_single_is_not(self):
        facts = [self.f("s1"), self.f("s2"), self.f("s3"), self.f("s3", err="Exit code 2\nsomething else")]
        ps = core.find_patterns(facts)
        self.assertEqual(len(ps), 1)
        self.assertEqual((ps[0]["id"], ps[0]["count"], ps[0]["sessions"]), ("P1", 3, 3))

    def test_two_sessions_or_one_looping_session_is_not_yet_a_pattern(self):
        self.assertEqual(core.find_patterns([self.f("s1"), self.f("s2")]), [])
        self.assertEqual(core.find_patterns([self.f("s1")] * 6), [])
        self.assertEqual(core.find_patterns([self.f(None)] * 3 + [self.f("s1")]), [])   # no session id: not a session
        self.assertEqual(len(core.find_patterns([self.f("s1"), self.f("s2")], min_sessions=2)), 1)

    def test_use_key_is_short_and_redacted(self):
        self.assertEqual(core.use_key("Bash", "cd /x && npm test -- --watch"), "Bash|npm test")
        self.assertNotIn(FAKE_SK, core.use_key("Bash", FAKE_SK + " run"))

    def test_fisher_lower(self):
        self.assertAlmostEqual(core.fisher_lower(2, 2, 0, 3), 0.1)
        self.assertAlmostEqual(core.fisher_lower(3, 3, 0, 3), 0.05)
        self.assertEqual(core.fisher_lower(3, 4, 0, 0), 1.0)
        self.assertAlmostEqual(core.fisher_lower(1, 10, 9, 10), 1.0, places=4)

    def test_noise_is_not_a_mistake(self):
        facts = [self.f(s, err="Exit code 1", cmd="grep foo bar.txt") for s in ("a", "b", "c")]
        facts += [self.f(s, interrupt=True) for s in ("a", "b", "c")]
        self.assertEqual(core.find_patterns(facts), [])


class CaptureTests(Base):
    def run_hook(self, payload, cwd):
        r = subprocess.run([sys.executable, str(ROOT / "scripts" / "capture.py")], input=json.dumps(payload),
                           capture_output=True, text=True, cwd=cwd, env={**os.environ})
        self.assertEqual(r.returncode, 0)
        self.assertEqual(r.stdout, "")   # never talks to the agent

    def test_failure_saved_redacted_with_project(self):
        proj = Path(self.tmp.name) / "proj"
        (proj / ".git").mkdir(parents=True)
        (proj / "sub").mkdir()
        self.run_hook({"hook_event_name": "PostToolUseFailure", "session_id": "s1", "cwd": str(proj / "sub"),
                       "tool_name": "Bash", "tool_input": {"command": "curl -H 'Authorization: Bearer " + FAKE_PW + "' x"},
                       "error": "Exit code 7\nfailed with api_key=" + FAKE_PW, "tool_use_id": "t1"}, cwd=str(proj))
        facts = core.load_facts()
        self.assertEqual(len(facts), 1)
        f = facts[0]
        self.assertEqual((f["tool"], f["exit_code"], f["project"], f["session"]), ("Bash", 7, str(proj), "s1"))
        raw = "".join(p.read_text() for p in core.facts_dir().glob("*.jsonl"))
        self.assertNotIn(FAKE_PW, raw)

    def test_compaction_summary_not_kept_and_bad_input_ignored(self):
        self.run_hook({"hook_event_name": "PostCompact", "session_id": "s1", "cwd": self.tmp.name, "trigger": "auto",
                       "compact_summary": "private plans " + FAKE_PW}, cwd=self.tmp.name)
        r = subprocess.run([sys.executable, str(ROOT / "scripts" / "capture.py")], input="not json",
                           capture_output=True, text=True)
        self.assertEqual(r.returncode, 0)
        facts = core.load_facts()
        self.assertEqual([f["event"] for f in facts], ["PostCompact"])
        self.assertNotIn("summary", facts[0])


class DataArgTests(unittest.TestCase):
    def test_data_arg_taken_out_and_used(self):
        old = {k: os.environ.pop(k, None) for k in ("AGENT_CHECKUP_DATA", "CLAUDE_PLUGIN_DATA")}
        try:
            with tempfile.TemporaryDirectory() as d:
                self.assertEqual(core.take_data_arg(["--json", "--data", d, "--history"]), ["--json", "--history"])
                self.assertEqual(core.data_dir(), Path(d))
                os.environ.pop("CLAUDE_PLUGIN_DATA")
                self.assertEqual(core.take_data_arg(["--data=" + d]), [])
                self.assertEqual(core.data_dir(), Path(d))
        finally:
            for k, v in old.items():
                os.environ.pop(k, None)
                if v is not None:
                    os.environ[k] = v

    def test_cli_reads_the_folder_given_by_data(self):
        with tempfile.TemporaryDirectory() as d:
            env = {k: v for k, v in os.environ.items() if k not in ("AGENT_CHECKUP_DATA", "CLAUDE_PLUGIN_DATA")}
            env["HOME"] = d
            subprocess.run([sys.executable, str(ROOT / "scripts" / "capture.py")], env={**env, "CLAUDE_PLUGIN_DATA": d + "/data"},
                           input=json.dumps({"hook_event_name": "PostToolUseFailure", "session_id": "s1", "cwd": d,
                                             "tool_name": "Bash", "tool_input": {"command": "make"}, "error": "Exit code 2\nmake: fail"}),
                           text=True, check=True)
            r = subprocess.run([sys.executable, str(ROOT / "scripts" / "checkup.py"), "--data", d + "/data", "--json",
                                "--project", d], env=env, capture_output=True, text=True, cwd=d)
            self.assertEqual(r.returncode, 0, r.stderr)
            self.assertIn("make", r.stdout)


class ReviewerRedactTests(unittest.TestCase):
    def test_more_secret_formats(self):
        cases = ["sk" + "_live_" + "a1B2c3D4e5F6g7H8", "AI" + "za" + "SyA1b2C3d4E5f6G7h8I9j0K1l2M3n4O5p6",
                 "https://hooks.slack.com/services/" + "T000/B000/XXXXsecret", "np" + "m_" + "a1b2c3d4e5f6g7h8i9j0",
                 "h" + "f_" + "a1b2c3d4e5f6g7h8i9j0k1"]
        for c in cases:
            self.assertNotIn(c, core.redact("x " + c + " y"), c)
        self.assertNotIn("hunter22", core.redact("postgres://bob:" + "hunter22" + "@db/x"))
        self.assertNotIn("hunter22", core.redact("mysql -u bob -p" + "hunter22"))
        self.assertNotIn("abc", core.redact("PASSWORD=" + "abc"))

    def test_one_and_two_character_values_are_redacted(self):
        for t, v in [("PASSWORD=" + "x", "=x"), ("pwd: " + "ab", ": ab"), ('{"token": "' + "q" + '"}', '"q"'),
                     ("api_key=" + "7", "=7")]:
            out = core.redact(t)
            self.assertIn("[redacted]", out, out)
            self.assertNotIn(v, out, out)

    def test_secret_on_the_cut_line_is_not_kept(self):
        f = core.failure_fact("mcp__x", {"q": "z" * 283 + " " + "sk" + "-" + "abcdefghijklmnop1234"}, "Exit code 1",
                              ts="t", session="s", cwd="/")
        self.assertNotIn("sk-abc", f["command"])

    def test_project_paths_are_normalised(self):
        with tempfile.TemporaryDirectory() as d:
            os.mkdir(os.path.join(d, ".git"))
            real = os.path.realpath(d)
            forms = [d + "/", os.path.join(d, "."), real, real.replace("/private/var/", "/var/", 1)]
            self.assertTrue(any(f != real and not f.startswith(real) for f in forms))   # a symlinked form is tested
            for form in forms:
                self.assertEqual(core.project_of(form), real)


if __name__ == "__main__":
    unittest.main()
