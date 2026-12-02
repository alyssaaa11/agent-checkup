"""agents.py: the per-agent scorecard (checkup.py --agents). Run: python3 -m unittest discover -s tests"""
from __future__ import annotations

import contextlib
import datetime as dt
import io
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
import agents  # noqa: E402
import checkup  # noqa: E402
import history  # noqa: E402


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        os.environ["AGENT_CHECKUP_DATA"] = str(Path(self.tmp.name) / "data")
        os.environ["AGENT_CHECKUP_KEEP_TEMP"] = "1"     # test folders live in the temp dir
        agents._AGENT_CACHE.clear()
        self.now = core.now()
        self.n = 0

    def tearDown(self):
        os.environ.pop("AGENT_CHECKUP_DATA", None)
        os.environ.pop("AGENT_CHECKUP_KEEP_TEMP", None)
        self.tmp.cleanup()

    def repo(self, name="repo"):
        p = Path(self.tmp.name) / name
        (p / ".git").mkdir(parents=True, exist_ok=True)
        return p

    def ts(self, days_ago: float) -> str:
        return core.iso(self.now - dt.timedelta(days=days_ago))

    def add_fail(self, cwd, session, days_ago, error="Exit code 1\nerror alpha happened", command="make"):
        self.n += 1
        core.append_fact(core.failure_fact("Bash", {"command": command}, error, ts=self.ts(days_ago), session=session,
                                           cwd=str(cwd), tool_use_id=f"id{self.n}"))

    def end(self, cwd, session, days_ago):
        core.append_fact({"ts": self.ts(days_ago), "event": "SessionEnd", "session": session, "cwd": str(cwd),
                          "project": core.project_of(str(cwd))})

    def build(self):
        return agents.build(now=self.now)

    def one(self, r, name):
        found = [a for a in r["agents"] if a["agent"] == name]
        self.assertEqual(len(found), 1, [a["agent"] for a in r["agents"]])
        return found[0]


class TrendTests(Base):
    def test_worse_week_is_flagged(self):
        p = self.repo("shop")
        for s in ("a", "b", "c"):
            self.end(p, s, 10)
        self.add_fail(p, "a", 10)
        for s in ("d", "e", "f"):
            for _ in range(4):
                self.add_fail(p, s, 2)
        a = self.one(self.build(), "shop")
        self.assertEqual(a["trend"], "worse")
        self.assertTrue(a["alert"])
        self.assertEqual((a["this_week"]["failures"], a["this_week"]["sessions"]), (12, 3))
        self.assertEqual((a["last_week"]["failures"], a["last_week"]["sessions"]), (1, 3))
        self.assertIn("!! shop: WORSE", agents.render(self.build()))

    def test_better_and_same(self):
        self.assertEqual(agents.trend(300.0, 5, 100.0, 5, 5), "better")
        self.assertEqual(agents.trend(100.0, 5, 110.0, 5, 6), "same")
        self.assertEqual(agents.trend(100.0, 5, 0.0, 0, 0), "idle")
        self.assertEqual(agents.trend(0.0, 0, 50.0, 4, 2), "new")
        self.assertEqual(agents.trend(10.0, 2, 900.0, 5, 45), "few")
        self.assertEqual(agents.trend(0.0, 5, 80.0, 5, 4), "same")   # 4 failures: too few to call worse

    def test_quiet_last_week_uses_the_weeks_before(self):
        p = self.repo("quiet")
        for s in ("a", "b", "c"):
            self.end(p, s, 20)
        self.end(p, "d", 9)
        for s in ("e", "f", "g"):
            for _ in range(3):
                self.add_fail(p, s, 1)
        a = self.one(self.build(), "quiet")
        self.assertEqual(a["last_week"]["period"], "the 3 weeks before")
        self.assertEqual(a["last_week"]["sessions"], 4)
        self.assertEqual(a["trend"], "worse")


class AgentTests(Base):
    def test_agents_in_one_repo_get_their_own_lines(self):
        p = self.repo("agents")
        for name in ("writer", "trader"):
            (p / name).mkdir()
            (p / name / "CLAUDE.md").write_text("# " + name)
        (p / "trader" / "scripts").mkdir()
        for s in ("w1", "w2", "w3"):
            self.add_fail(p / "writer", s, 1)
        for s in ("t1", "t2", "t3"):
            self.add_fail(p / "trader" / "scripts", s, 1, error="Exit code 2\nfatal: bad thing", command="git push")
        r = self.build()
        names = sorted(a["agent"] for a in r["agents"])
        self.assertEqual(names, ["trader", "writer"])
        self.assertEqual(self.one(r, "trader")["repo"], str(p))
        self.assertEqual(self.one(r, "trader")["this_week"]["failures"], 3)

    def test_plain_project_is_one_agent(self):
        p = self.repo("plain")
        (p / "src").mkdir()
        for s in ("a", "b", "c"):
            self.add_fail(p / "src", s, 1)
        self.assertEqual(self.one(self.build(), "plain")["project"], str(p))

    def test_same_folder_name_gets_parent(self):
        names = agents._names(["/x/one/app", "/x/two/app", "/x/solo"])
        self.assertEqual(names, {"/x/one/app": "one/app", "/x/two/app": "two/app", "/x/solo": "solo"})

    def test_temp_folders_left_out(self):
        os.environ.pop("AGENT_CHECKUP_KEEP_TEMP", None)
        self.assertTrue(agents.is_temp(str(Path(self.tmp.name) / "x")))
        self.assertTrue(agents.is_temp("/private/tmp/claude-501/scratchpad/proj"))
        self.assertFalse(agents.is_temp("/Users/me/agents/writer"))

    def test_small_folders_are_summarised_not_listed(self):
        p = self.repo("tiny")
        self.end(p, "a", 1)
        r = self.build()
        self.assertEqual(r["agents"], [])
        self.assertEqual(r["small"], ["tiny"])
        self.assertIn("Not shown, under 3 sessions in 2 weeks: 1 folders (tiny)", agents.render(r))


class TeamTests(Base):
    def make(self, path, marker="CLAUDE.md"):
        path.mkdir(parents=True, exist_ok=True)
        (path / marker).write_text("x")
        return path

    def test_team_with_members_and_lead(self):
        repo = self.repo("swarms")
        team = self.make(repo / "finder-team")
        (team / ".swarm").mkdir()
        scout, critic = self.make(team / "scout"), self.make(team / "critic")
        for s in ("l1", "l2", "l3"):
            self.end(team, s, 1)
        for s in ("s1", "s2", "s3"):
            self.add_fail(scout, s, 1)
        for s in ("c1", "c2", "c3"):
            self.end(critic, s, 1)
        r = self.build()
        self.assertEqual(r["agents"], [])
        self.assertEqual(len(r["teams"]), 1)
        t = r["teams"][0]
        self.assertEqual((t["agent"], len(t["members"])), ("finder-team", 3))
        self.assertEqual((t["this_week"]["failures"], t["this_week"]["sessions"]), (3, 9))
        self.assertEqual(sorted(m["role"] for m in t["members"]), ["lead", "member", "member"])
        text = agents.render(r)
        self.assertIn("TEAMS", text)
        self.assertIn("finder-team (team of 3)", text)
        self.assertIn("   scout: new this week", text)

    def test_team_totals_use_the_same_weeks_for_every_member(self):
        repo = self.repo("swarms")
        team = self.make(repo / "crew")
        (team / ".swarm").mkdir()
        scout = self.make(team / "scout")
        for s in ("o1", "o2", "o3"):
            self.add_fail(team, s, 20)       # lead: busy 3 weeks ago ...
        self.end(team, "l1", 9)               # ... quiet last week, so its own line uses the weeks before
        for s in ("s1", "s2", "s3"):
            self.end(scout, s, 9)
            self.add_fail(scout, s + "x", 1)
        t = self.build()["teams"][0]
        lead = [m for m in t["members"] if m["role"] == "lead"][0]
        self.assertEqual(lead["last_week"]["period"], "the 3 weeks before")
        self.assertEqual((t["last_week"]["period"], t["last_week"]["failures"], t["last_week"]["sessions"]),
                         ("last week", 0, 4))

    def test_repo_root_holding_separate_agents_is_not_a_team(self):
        repo = self.repo("agents")
        (repo / "CLAUDE.md").write_text("shared notes")
        for name in ("writer", "trader"):
            d = self.make(repo / name)
            for s in ("a", "b", "c"):
                self.end(d, name + s, 1)
        r = self.build()
        self.assertEqual(r["teams"], [])
        self.assertEqual(sorted(a["agent"] for a in r["agents"]), ["trader", "writer"])

    def test_wiki_and_dated_run_folders_belong_to_their_agent(self):
        repo = self.repo("solo")
        bot = self.make(repo / "bot")
        self.make(bot / "bot-wiki")
        self.make(bot / "runs" / "2026-11-29-research")
        self.add_fail(bot / "bot-wiki", "a", 1)
        self.add_fail(bot / "runs" / "2026-11-29-research", "b", 1)
        self.end(bot, "c", 1)
        r = self.build()
        self.assertEqual([a["agent"] for a in r["agents"]], ["bot"])
        self.assertEqual(r["agents"][0]["this_week"]["sessions"], 3)
        self.assertEqual(r["teams"], [])

    def test_folder_without_git_still_finds_its_agent(self):
        bot = self.make(Path(self.tmp.name) / "nogit" / "helper")
        self.make(bot / "helper-wiki")
        self.assertEqual(agents.agent_of(str(bot / "helper-wiki")), str(bot))


class MistakeTests(Base):
    def test_new_mistake_only_against_older_weeks(self):
        p = self.repo("bot")
        for s in ("o1", "o2", "o3"):
            self.add_fail(p, s, 15, error="Exit code 1\nold trouble", command="pytest")
        for s in ("n1", "n2"):
            self.add_fail(p, s, 1, error="Exit code 1\nold trouble", command="pytest")
            self.add_fail(p, s, 1, error="Exit code 1\nbrand new trouble", command="cargo build")
        self.end(p, "n3", 1)
        a = self.one(self.build(), "bot")
        self.assertEqual([m["label"] for m in a["new_mistakes"]], ["Bash cargo build: brand new trouble"])
        self.assertTrue(a["alert"])
        self.assertIn("new mistake: Bash cargo build: brand new trouble", agents.render(self.build()))

    def test_brand_new_agent_has_no_new_mistake_alert(self):
        p = self.repo("fresh")
        for s in ("a", "b", "c"):
            self.add_fail(p, s, 1)
        a = self.one(self.build(), "fresh")
        self.assertEqual((a["trend"], a["new_mistakes"], a["alert"]), ("new", [], False))

    def test_best_fix_is_the_biggest_repeated_mistake(self):
        p = self.repo("fixme")
        for s in ("a", "b", "c"):
            self.add_fail(p, s, 1, error="Exit code 1\nsmall thing", command="make x")
        for s in ("a", "b", "c"):
            for _ in range(3):
                self.add_fail(p, s, 2, error="Exit code 1\nbig thing", command="npm test")
        self.add_fail(p, "d", 2, error="Exit code 1\nonce", command="npm run x")
        tf = self.one(self.build(), "fixme")["top_fix"]
        self.assertEqual((tf["label"], tf["count"], tf["sessions"], tf["share"]), ("Bash npm test: big thing", 9, 3, 69))
        self.assertIn("run /agent-checkup:fix", agents.render(self.build()))

    def test_blocked_commands_not_counted(self):
        p = self.repo("guarded")
        for s in ("a", "b", "c"):
            self.add_fail(p, s, 1, error="PreToolUse:Bash hook error: blocked by policy")
        self.assertEqual(self.one(self.build(), "guarded")["this_week"]["failures"], 0)

    def test_rule_grades(self):
        g = agents.grades([{"status": "hit", "final": True}, {"status": "hit", "final": False}, {"status": "missed"},
                           {"status": "pending"}, {"status": "removed"}, {"status": "control", "kind": "control"}])
        self.assertEqual(g, {"worked": 1, "failed": 1, "pending": 2})


class CliAndHistoryTests(Base):
    def test_cli_json(self):
        p = self.repo("cli")
        for s in ("a", "b", "c"):
            self.add_fail(p, s, 1)
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            checkup.main(["--agents", "--json"])
        out = json.loads(buf.getvalue())
        self.assertEqual(set(out), {"days", "history", "agents", "teams", "small", "alerts"})
        self.assertEqual(set(out["agents"][0]), {"agent", "project", "repo", "trend", "this_week", "last_week",
                                                 "alert", "new_mistakes", "top_fix", "rules"})

    def test_empty(self):
        self.assertIn("No sessions seen in the last 2 weeks", agents.render(self.build()))

    def test_history_sessions_are_split_by_agent(self):
        p = self.repo("hist")
        (p / "a").mkdir()
        (p / "a" / "AGENTS.md").write_text("rules")
        root = Path(self.tmp.name) / "projects"
        (root / "x").mkdir(parents=True)
        lines = []
        for i, sid in enumerate(("h1", "h2", "h3")):
            cwd = str(p / "a")
            ts = self.ts(1)
            lines.append({"type": "assistant", "sessionId": sid, "cwd": cwd, "timestamp": ts, "message": {"content": [
                {"type": "tool_use", "id": "u" + sid, "name": "Bash", "input": {"command": "pytest"}}]}})
            lines.append({"type": "user", "sessionId": sid, "cwd": cwd, "timestamp": ts, "message": {"content": [
                {"type": "tool_result", "tool_use_id": "u" + sid, "is_error": True, "content": "Exit code 1\nboom"}]}})
        (root / "x" / "t.jsonl").write_text("\n".join(json.dumps(l) for l in lines) + "\n")
        orig = history.default_root
        history.default_root = lambda: root
        try:
            self.assertEqual(history.session_table()["h1"]["cwd"], str(p / "a"))
            r = agents.build(use_history=True, now=self.now)
        finally:
            history.default_root = orig
        a = self.one(r, "a")
        self.assertEqual((a["this_week"]["failures"], a["this_week"]["sessions"]), (3, 3))


if __name__ == "__main__":
    unittest.main()
