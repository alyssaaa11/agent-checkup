#!/usr/bin/env python3
"""Per-agent scorecard: one line per agent (project folder) with this week vs last week, a "going bad" alert,
the one fix that would help most, and how that agent's rules were graded. Local files only, no network.

An agent is the nearest folder above a session's working folder that holds its own CLAUDE.md, AGENTS.md or .claude/
folder, looking no higher than the git repo (core.project_of). So several agents kept in one repo each get their own
line, and a plain project is one agent. Used by checkup.py --agents.
"""
from __future__ import annotations

import datetime as dt
import os
import re
import sys
sys.dont_write_bytecode = True   # never write .pyc files into the plugin folder

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import core  # noqa: E402

WEEK = dt.timedelta(days=7)
LOOKBACK_WEEKS = 4          # new-mistake check and top fix look this far back
MIN_SESSIONS = 3            # fewer sessions than this in a week: too few to call a trend
WORSE_RATIO, BETTER_RATIO = 1.5, 0.67
MIN_RATE_CHANGE = 20.0      # per 100 sessions: smaller moves are noise
MIN_WORSE_FAILURES = 5      # a "worse" week needs at least this many real failures
NEW_MIN_SESSIONS = 2        # a new mistake must show up in at least this many sessions this week
TEMP_ROOTS = ("/tmp/", "/private/tmp/", "/var/folders/", "/private/var/folders/")


def _import(name: str):
    try:
        return __import__(name)
    except ImportError:
        return None


_AGENT_CACHE: dict = {}
MARKERS = ("CLAUDE.md", "AGENTS.md", ".claude")


RUN_FOLDER = re.compile(r"^\d{4}-\d{2}-\d{2}")


def _not_an_agent(name: str) -> bool:
    """A wiki vault is its agent's memory and a dated folder (2026-11-29-…) is one run of it: both belong to the
    agent above them, even when they hold their own CLAUDE.md."""
    return name.endswith("-wiki") or bool(RUN_FOLDER.match(name))


def agent_of(cwd: str) -> str:
    """The agent a session belongs to (see the module docstring). Falls back to the project."""
    if cwd in _AGENT_CACHE:
        return _AGENT_CACHE[cwd]
    from pathlib import Path
    project = core.project_of(cwd or "")
    p = Path(os.path.realpath(os.path.expanduser(cwd or ".")))
    in_git = (Path(project) / ".git").exists()
    home = Path.home().resolve()
    out = project
    for q in [p, *p.parents]:
        if not in_git and (q == home or q == q.parent):
            break
        if any((q / m).exists() for m in MARKERS) and not _not_an_agent(q.name):
            out = str(q)
            break
        if in_git and str(q) == project:
            break
    _AGENT_CACHE[cwd] = out
    return out


def team_of(agent: str) -> str | None:
    """The team folder an agent belongs to: the nearest folder above it that has its own CLAUDE.md, AGENTS.md or
    .claude/ and is either a hivey team (.swarm/) or inside the git repo (not the repo root, which often just holds
    many separate agents). Never the home folder."""
    from pathlib import Path
    home = Path.home().resolve()
    root = core.project_of(agent)
    p = Path(agent)
    for q in p.parents:
        if q == home or q == q.parent:
            return None
        if (any((q / m).exists() for m in MARKERS) and not _not_an_agent(q.name)
                and ((q / ".swarm").is_dir() or str(q) != root)):
            return str(q)
        if str(q) == root:
            return None
    return None


def _agent(f: dict) -> str:
    return agent_of(f.get("cwd") or "") if f.get("cwd") else (f.get("project") or "?")


def _in(ts: str, start: dt.datetime, end: dt.datetime) -> bool:
    t = core.parse_ts(ts or "")
    return t is not None and start <= t < end


def collect(use_history: bool, now: dt.datetime):
    """(facts, {project: {session id: (first, last)}}) for the lookback window, live hook facts plus past transcripts."""
    start = now - WEEK * LOOKBACK_WEEKS
    live = core.load_facts(since=start)
    facts = list(live)
    spans: dict = {}

    def touch(project, sid, ts):
        if not project or not sid or not ts:
            return
        first, last = spans.setdefault(project, {}).get(sid, (ts, ts))
        spans[project][sid] = (min(first, ts), max(last, ts))

    for f in live:
        touch(_agent(f), f.get("session"), f.get("ts"))
    if use_history:
        history = _import("history")
        if history is not None:
            seen = {f.get("tool_use_id") for f in live if f.get("tool_use_id")}
            facts += [f for f in history.all_facts() if f.get("tool_use_id") not in seen and _in(f.get("ts"), start, now + WEEK)]
            for sid, i in history.session_table().items():
                if _in(i.get("last", ""), start, now + WEEK):
                    a = agent_of(i["cwd"]) if i.get("cwd") else i.get("project")
                    touch(a, sid, i.get("first") or i.get("last"))
                    touch(a, sid, i.get("last"))
    return facts, spans


def is_temp(project: str) -> bool:
    """Throwaway folders (temp dirs, scratchpads) are not agents: tests and one-off scripts run there."""
    import tempfile
    p = (project or "").rstrip("/") + "/"
    roots = TEMP_ROOTS + (os.path.realpath(tempfile.gettempdir()).rstrip("/") + "/",)
    return p.startswith(roots) and not os.environ.get("AGENT_CHECKUP_KEEP_TEMP")


def _sessions_between(spans: dict, start: dt.datetime, end: dt.datetime) -> int:
    """Sessions active at any time in [start, end)."""
    n = 0
    for first, last in spans.values():
        a, b = core.parse_ts(first), core.parse_ts(last)
        if a is not None and b is not None and b >= start and a < end:
            n += 1
    return n


def trend(r0: float, n0: int, r1: float, n1: int, fails1: int) -> str:
    """better, same, worse, new (no sessions last week), idle (none this week) or few (too few sessions to tell)."""
    if n1 == 0:
        return "idle"
    if n0 == 0:
        return "new"
    if n0 < MIN_SESSIONS or n1 < MIN_SESSIONS:
        return "few"
    if r1 >= r0 * WORSE_RATIO and r1 - r0 >= MIN_RATE_CHANGE and fails1 >= MIN_WORSE_FAILURES:
        return "worse"
    if r1 <= r0 * BETTER_RATIO and r0 - r1 >= MIN_RATE_CHANGE:
        return "better"
    return "same"


def _label(sig: str) -> str:
    tool, head, err = (sig.split("|", 2) + ["", ""])[:3]
    return f"{tool} {head}: {err}".replace("  ", " ").strip()


def new_mistakes(this_week: list, before: list) -> list:
    """Mistakes seen this week in NEW_MIN_SESSIONS+ sessions that never showed up in the weeks before."""
    old = {core.signature(f) for f in before}
    groups: dict = {}
    for f in this_week:
        s = core.signature(f)
        if s not in old:
            groups.setdefault(s, []).append(f)
    out = []
    for sig, fs in groups.items():
        sessions = {f.get("session") for f in fs if f.get("session")}
        if len(sessions) >= NEW_MIN_SESSIONS:
            out.append({"signature": sig, "label": _label(sig), "count": len(fs), "sessions": len(sessions)})
    out.sort(key=lambda m: (-m["sessions"], -m["count"], m["signature"]))
    return out[:3]


def top_fix(project: str, fails: list) -> dict | None:
    """The repeated mistake without a rule or check yet that makes up the biggest share of this agent's failures."""
    fix = _import("fix")
    agents_md = _import("agents_md")
    active = set()
    if agents_md is not None:
        try:
            active = {b["id"] for b in agents_md.list_blocks(project)}
        except Exception:
            active = set()
    checks = _import("checks")
    if checks is not None:
        try:
            active |= {c["fix_id"] for c in checks.for_project(project)}
        except Exception:
            pass
    for p in sorted(core.find_patterns(fails), key=lambda p: (-p["count"], -p["sessions"])):
        fid = fix.fix_id_for(project, p["signature"]) if fix is not None else None
        if fid in active:
            continue
        return {"signature": p["signature"], "label": _label(p["signature"]), "count": p["count"],
                "sessions": p["sessions"], "share": round(100.0 * p["count"] / max(1, len(fails)))}
    return None


def _rule_hits_agent(rec: dict, fails: list) -> bool:
    """A rule written for a repo with several agents counts for an agent that had that mistake."""
    sigs = set(rec.get("signatures") or [])
    return any(core.signature(f) in sigs for f in fails)


def grades(records: list) -> dict:
    """{worked, failed, pending} for an agent's rules (comparison holds and removed rules are left out)."""
    g = {"worked": 0, "failed": 0, "pending": 0}
    for r in records:
        if r.get("kind") == "control" or r.get("status") == "removed":
            continue
        if r.get("status") == "hit" and r.get("final"):
            g["worked"] += 1
        elif r.get("status") == "missed":
            g["failed"] += 1
        else:
            g["pending"] += 1
    return g


def _names(projects: list) -> dict:
    """Short names: the folder name, or parent/folder when two agents share a folder name."""
    base = {p: os.path.basename(p.rstrip("/")) or p for p in projects}
    counts: dict = {}
    for b in base.values():
        counts[b] = counts.get(b, 0) + 1
    return {p: (b if counts[b] == 1 else "/".join(p.rstrip("/").split("/")[-2:])) for p, b in base.items()}


def build(use_history: bool = False, now: dt.datetime | None = None) -> dict:
    now = now or core.now()
    w1, w0, w_start = now - WEEK, now - 2 * WEEK, now - WEEK * LOOKBACK_WEEKS
    facts, spans = collect(use_history, now)
    fails = core.real_failures(facts)
    by_proj: dict = {}
    for f in fails:
        by_proj.setdefault(_agent(f), []).append(f)
    predict = _import("predict")
    preds: dict = {}
    if predict is not None:
        try:
            for r in predict.check(None, now=now):
                preds.setdefault(r.get("project"), []).append(r)   # rules live in the project's AGENTS.md
        except Exception:
            preds = {}
    projects = sorted(p for p in set(spans) | set(by_proj) if not is_temp(p))
    names = _names(projects)
    agents = []
    for p in projects:
        pf = by_proj.get(p, [])
        sp = spans.get(p, {})
        repo = core.project_of(p)
        f1 = [f for f in pf if _in(f.get("ts"), w1, now + WEEK)]
        f0 = [f for f in pf if _in(f.get("ts"), w0, w1)]
        older = [f for f in pf if _in(f.get("ts"), w_start, w1)]
        n1, n0 = _sessions_between(sp, w1, now + WEEK), _sessions_between(sp, w0, w1)
        n_older = _sessions_between(sp, w_start, w1)
        if n1 == 0 and n0 == 0:
            continue
        raw_last = {"failures": len(f0), "sessions": n0}
        raw_before = {"failures": len(older), "sessions": _sessions_between(sp, w_start, w1)}
        base = "last week"
        if n0 < MIN_SESSIONS and _sessions_between(sp, w_start, w1) >= MIN_SESSIONS:
            # a quiet last week: compare with the 3 weeks before this one instead
            f0, n0, base = older, _sessions_between(sp, w_start, w1), f"the {LOOKBACK_WEEKS - 1} weeks before"
        r1, r0 = (core.per100(len(f1), n1) if n1 else 0.0), (core.per100(len(f0), n0) if n0 else 0.0)
        t = trend(r0, n0, r1, n1, len(f1))
        new = new_mistakes(f1, older) if n1 and n_older else []   # a brand-new agent has nothing to compare with
        agents.append({"agent": names[p], "project": p, "repo": repo, "trend": t,
                       "this_week": {"failures": len(f1), "sessions": n1, "per100": r1},
                       "last_week": {"failures": len(f0), "sessions": n0, "per100": r0, "period": base},
                       "alert": t == "worse" or bool(new), "new_mistakes": new,
                       "top_fix": top_fix(core.project_of(p), pf), "_raw": (raw_last, raw_before),
                       "rules": grades([x for x in preds.get(core.project_of(p), []) if p == core.project_of(p)
                                        or _rule_hits_agent(x, pf)])})
    teams = group_teams(agents)
    for a in agents:
        a.pop("_raw", None)
    in_team = {m["project"] for t in teams for m in t["members"]}
    agents = [a for a in agents if a["project"] not in in_team]
    small = [a for a in agents if not a["alert"] and a["this_week"]["sessions"] + a["last_week"]["sessions"] < MIN_SESSIONS]
    agents = [a for a in agents if a not in small]
    agents.sort(key=_order)
    teams.sort(key=_order)
    return {"days": 7, "history": use_history, "agents": agents, "teams": teams,
            "small": sorted(a["agent"] for a in small),
            "alerts": sum(1 for a in agents if a["alert"]) + sum(1 for t in teams if t["alert"])}


ORDER = {"worse": 0, "new": 1, "same": 2, "few": 3, "better": 4, "idle": 5}


def _order(a: dict):
    return (not a["alert"], ORDER.get(a["trend"], 9), -a["this_week"]["per100"], a["agent"])


def group_teams(agents: list) -> list:
    """Teams with 2+ agents seen (the team folder's own sessions count as its lead), with totals and a trend."""
    by_team: dict = {}
    for a in agents:
        t = team_of(a["project"])
        if t:
            by_team.setdefault(t, []).append(a)
    teams = []
    for t, members in by_team.items():
        lead = [a for a in agents if a["project"] == t]
        members = lead + [m for m in members if m["project"] != t]
        if len(members) < 2:
            continue
        tw = {k: sum(m["this_week"][k] for m in members) for k in ("failures", "sessions")}
        lw = {k: sum(m["_raw"][0][k] for m in members) for k in ("failures", "sessions")}
        lw["period"] = "last week"
        if lw["sessions"] < MIN_SESSIONS:
            before = {k: sum(m["_raw"][1][k] for m in members) for k in ("failures", "sessions")}
            if before["sessions"] >= MIN_SESSIONS:
                lw = dict(before, period=f"the {LOOKBACK_WEEKS - 1} weeks before")
        tw["per100"] = core.per100(tw["failures"], tw["sessions"]) if tw["sessions"] else 0.0
        lw["per100"] = core.per100(lw["failures"], lw["sessions"]) if lw["sessions"] else 0.0
        trend_ = trend(lw["per100"], lw["sessions"], tw["per100"], tw["sessions"], tw["failures"])
        for m in members:
            m["role"] = "lead" if m["project"] == t else "member"
        members.sort(key=_order)
        teams.append({"agent": os.path.basename(t.rstrip("/")), "project": t, "trend": trend_, "this_week": tw,
                      "last_week": lw, "alert": trend_ == "worse" or any(m["alert"] for m in members),
                      "members": members})
    return teams


TREND_WORDS = {"worse": "WORSE", "better": "better", "same": "about the same", "new": "new this week",
               "idle": "no sessions this week", "few": "too few sessions to tell"}


def _agent_block(L: list, a: dict, indent: str = "", name: str | None = None) -> None:
    tw, lw = a["this_week"], a["last_week"]
    pad = indent + "   "
    L.append("")
    L.append(f"{indent}{'!! ' if a['alert'] else ''}{name or a['agent']}: {TREND_WORDS.get(a['trend'], a['trend'])}")
    L.append(f"{pad}this week {tw['failures']} mistakes in {tw['sessions']} sessions ({tw['per100']} per 100); "
             f"{lw.get('period', 'last week')} {lw['failures']} in {lw['sessions']} ({lw['per100']} per 100)")
    for m in a["new_mistakes"]:
        L.append(f"{pad}new mistake: {m['label']}  ({m['count']} times, {m['sessions']} sessions)")
    tf = a["top_fix"]
    if tf:
        L.append(f"{pad}best fix: {tf['label']}  ({tf['count']} times, {tf['sessions']} sessions, "
                 f"{tf['share']}% of its mistakes in {LOOKBACK_WEEKS} weeks). In {a['project']} run /agent-checkup:fix")
    g = a["rules"]
    if any(g.values()):
        L.append(f"{pad}rules: {g['worked']} worked, {g['failed']} didn't, {g['pending']} still being checked")


def render(r: dict) -> str:
    L = ["Agent Checkup: your agents and teams, this week vs last week"]
    teams = r.get("teams") or []
    if not r["agents"] and not teams and not r.get("small"):
        L.append("No sessions seen in the last 2 weeks."
                 + ("" if r["history"] else " Run with --history to read your past sessions."))
        return "\n".join(L)
    plural = lambda n, w: f"{n} {w}" + ("" if n == 1 else "s")
    what = plural(len(r["agents"]), "agent") + (f" and {plural(len(teams), 'team')}" if teams else "")
    L.append(f"{what}, {r['alerts']} {'needs' if r['alerts'] == 1 else 'need'} a look." if r["alerts"] else f"{what}, none getting worse.")
    if teams:
        L += ["", "TEAMS"]
        for t in teams:
            tw, lw = t["this_week"], t["last_week"]
            L.append("")
            L.append(f"{'!! ' if t['alert'] else ''}{t['agent']} (team of {len(t['members'])}): "
                     f"{TREND_WORDS.get(t['trend'], t['trend'])}")
            L.append(f"   all together: this week {tw['failures']} mistakes in {tw['sessions']} sessions "
                     f"({tw['per100']} per 100); {lw.get('period', 'last week')} {lw['failures']} in {lw['sessions']} "
                     f"({lw['per100']} per 100)")
            for m in t["members"]:
                _agent_block(L, m, indent="   ", name="lead" if m.get("role") == "lead" else m["agent"].split("/")[-1])
    if r["agents"]:
        L += ["", "AGENTS"]
        for a in r["agents"]:
            _agent_block(L, a)
    if r.get("small"):
        L += ["", f"Not shown, under {MIN_SESSIONS} sessions in 2 weeks: {len(r['small'])} folders"
              f" ({', '.join(r['small'][:5])}{', …' if len(r['small']) > 5 else ''})"]
    L.append("")
    L.append("(An agent is a folder with its own CLAUDE.md or AGENTS.md; a team is a folder whose agents sit inside it. "
             "Mistakes per 100 sessions; commands blocked by you or your setup are not counted. Temp folders are left out.)")
    return "\n".join(L)
