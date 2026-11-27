"""history.py: reads synthetic transcripts. Run: python3 -m unittest discover -s tests"""
from __future__ import annotations

import datetime as dt
import json
import os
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
import history  # noqa: E402

FAKE_SK = "sk" + "-" + "abcdefghijklmnop1234"


def use(i, name, inp, ts, sid, cwd):
    return {"type": "assistant", "sessionId": sid, "cwd": cwd, "timestamp": ts,
            "message": {"content": [{"type": "tool_use", "id": i, "name": name, "input": inp}]}}


def result(i, content, ts, sid, cwd, err=True):
    b = {"type": "tool_result", "tool_use_id": i, "content": content}
    if err:
        b["is_error"] = True
    return {"type": "user", "sessionId": sid, "cwd": cwd, "timestamp": ts, "message": {"content": [b]}}


def write(path: Path, lines):
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "w") as fh:
        for l in lines:
            fh.write((l if isinstance(l, str) else json.dumps(l)) + "\n")


class HistoryTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name) / "projects"
        self.proj = Path(self.tmp.name) / "work" / "app"
        (self.proj / ".git").mkdir(parents=True)
        self.cwd = str(self.proj / "src")
        os.environ["AGENT_CHECKUP_DATA"] = str(Path(self.tmp.name) / "data")
        self.ts = core.iso()

    def tearDown(self):
        os.environ.pop("AGENT_CHECKUP_DATA", None)
        self.tmp.cleanup()

    def test_error_paired_with_tool_use(self):
        write(self.root / "a" / "s1.jsonl", [
            use("t1", "Bash", {"command": "npm test"}, self.ts, "s1", self.cwd),
            result("t1", "Exit code 2\nboom error", self.ts, "s1", self.cwd)])
        facts, ids = history.scan(self.root)
        self.assertEqual(len(facts), 1)
        f = facts[0]
        self.assertEqual((f["tool"], f["command"], f["exit_code"], f["source"], f["tool_use_id"]),
                         ("Bash", "npm test", 2, "history", "t1"))
        self.assertEqual(f["project"], str(self.proj))
        self.assertEqual(ids, {"s1"})

    def test_string_and_list_content(self):
        write(self.root / "a" / "s1.jsonl", [
            use("a", "Bash", {"command": "x"}, self.ts, "s1", self.cwd),
            result("a", "plain string failure", self.ts, "s1", self.cwd),
            use("b", "Bash", {"command": "y"}, self.ts, "s1", self.cwd),
            result("b", [{"type": "text", "text": "list one"}, {"type": "text", "text": "list two"}], self.ts, "s1", self.cwd)])
        errs = sorted(f["error"] for f in history.scan(self.root)[0])
        self.assertEqual(errs, ["list one\nlist two", "plain string failure"])

    def test_bad_lines_and_non_errors_skipped(self):
        write(self.root / "a" / "s1.jsonl", [
            "{not json", "[1,2]", '"just a string"', "",
            use("a", "Bash", {"command": "ok"}, self.ts, "s1", self.cwd),
            result("a", "fine", self.ts, "s1", self.cwd, err=False),
            use("b", "Bash", {"command": "bad"}, self.ts, "s1", self.cwd),
            result("b", "real failure", self.ts, "s1", self.cwd)])
        facts, _ = history.scan(self.root)
        self.assertEqual([f["command"] for f in facts], ["bad"])

    def test_user_rejected_skipped(self):
        write(self.root / "a" / "s1.jsonl", [
            use("a", "Bash", {"command": "rm x"}, self.ts, "s1", self.cwd),
            result("a", "The user doesn't want to proceed with this tool use.", self.ts, "s1", self.cwd)])
        facts, ids = history.scan(self.root)
        self.assertEqual(facts, [])
        self.assertEqual(ids, {"s1"})

    def test_secrets_redacted(self):
        write(self.root / "a" / "s1.jsonl", [
            use("a", "Bash", {"command": "curl -H x " + FAKE_SK}, self.ts, "s1", self.cwd),
            result("a", "denied for key " + FAKE_SK, self.ts, "s1", self.cwd)])
        f = history.scan(self.root)[0][0]
        self.assertNotIn(FAKE_SK, json.dumps(f))
        self.assertIn("[redacted]", f["error"])
        orig = history.default_root
        history.default_root = lambda: self.root
        try:
            history.load()
        finally:
            history.default_root = orig
        cache = (Path(os.environ["AGENT_CHECKUP_DATA"]) / "history.json").read_text()
        self.assertNotIn(FAKE_SK, cache)
        self.assertIn("[redacted]", cache)

    def test_sessions_without_failures_counted(self):
        write(self.root / "a" / "s1.jsonl", [use("a", "Bash", {"command": "x"}, self.ts, "s1", self.cwd),
                                              result("a", "fail", self.ts, "s1", self.cwd)])
        write(self.root / "a" / "s2.jsonl", [use("b", "Bash", {"command": "x"}, self.ts, "s2", self.cwd),
                                              result("b", "fine", self.ts, "s2", self.cwd, err=False)])
        facts, ids = history.scan(self.root)
        self.assertEqual((len(facts), ids), (1, {"s1", "s2"}))

    def test_since_filters_facts_and_sessions(self):
        old = "2020-01-01T00:00:00+00:00"
        write(self.root / "a" / "old.jsonl", [use("a", "Bash", {"command": "x"}, old, "old", self.cwd),
                                               result("a", "old fail", old, "old", self.cwd)])
        write(self.root / "a" / "new.jsonl", [use("b", "Bash", {"command": "x"}, self.ts, "new", self.cwd),
                                               result("b", "new fail", self.ts, "new", self.cwd)])
        since = core.now() - dt.timedelta(days=7)
        facts, ids = history.scan(self.root, since=since)
        self.assertEqual(([f["error"] for f in facts], ids), (["new fail"], {"new"}))

    def test_huge_input_and_missing_tool_use(self):
        write(self.root / "a" / "s1.jsonl", [
            use("a", "Write", {"file_path": "/x/y.txt", "content": "z" * 500000}, self.ts, "s1", self.cwd),
            result("a", "write failed", self.ts, "s1", self.cwd),
            result("ghost", "orphan failure", self.ts, "s1", self.cwd)])
        facts, _ = history.scan(self.root)
        self.assertEqual(sorted(f["tool"] for f in facts), ["?", "Write"])
        self.assertEqual([f for f in facts if f["tool"] == "Write"][0]["command"], "/x/y.txt")

    def test_load_by_project_with_cache(self):
        other = Path(self.tmp.name) / "work" / "other"
        (other / ".git").mkdir(parents=True)
        write(self.root / "a" / "s1.jsonl", [use("a", "Bash", {"command": "x"}, self.ts, "s1", self.cwd),
                                              result("a", "fail A", self.ts, "s1", self.cwd)])
        write(self.root / "b" / "s2.jsonl", [use("b", "Bash", {"command": "x"}, self.ts, "s2", str(other)),
                                              result("b", "fail B", self.ts, "s2", str(other))])
        orig = history.default_root
        history.default_root = lambda: self.root
        try:
            facts, n = history.load(str(self.proj))
            self.assertEqual(([f["error"] for f in facts], n), (["fail A"], 1))
            self.assertEqual(history.load()[1], 2)
            write(self.root / "b" / "s3.jsonl", [use("c", "Bash", {"command": "x"}, self.ts, "s3", str(other))])
            os.environ.pop("AGENT_CHECKUP_NO_CACHE", None)   # this test checks the cache itself
            try:
                self.assertEqual(history.load()[1], 2)  # served from the cache
            finally:
                os.environ["AGENT_CHECKUP_NO_CACHE"] = "1"
            self.assertTrue((Path(os.environ["AGENT_CHECKUP_DATA"]) / "history.json").exists())
        finally:
            history.default_root = orig

    def test_missing_root(self):
        self.assertEqual(history.scan(Path(self.tmp.name) / "nope"), ([], set()))


if __name__ == "__main__":
    unittest.main()
