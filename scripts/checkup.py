#!/usr/bin/env python3
"""The checkup report: failures, top causes, repeated mistakes, predictions and fix receipts. Local files only."""
from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import sys
sys.dont_write_bytecode = True   # never write .pyc files into the plugin folder

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import core  # noqa: E402

try:
    import predict  # written separately; the report works without it
except ImportError:
    predict = None

DAYS = 7
INSTALL_LINE = "/plugin marketplace add <owner>/agent-checkup"


def gather(project: str | None, use_history: bool, days: int = DAYS):
    """(real failures, session count) in the window; live hook facts, plus past transcripts with use_history."""
    since = core.now() - dt.timedelta(days=days)
    live = core.load_facts(since=since, project=project)
    facts = list(live)
    ids = {f.get("session") for f in live if f.get("session")}
    if use_history:
        import history
        hfacts, _ = history.load(project, since)
        seen = {f.get("tool_use_id") for f in live if f.get("tool_use_id")}
        facts += [f for f in hfacts if f.get("tool_use_id") not in seen]
        ids |= history.session_ids(project, since)
    return core.real_failures(facts), len(ids), core.blocked_counts(facts)


def label(sig: str) -> str:
    tool, head, err = (sig.split("|", 2) + ["", ""])[:3]
    return f"{tool} {head}: {err}".replace("  ", " ").strip()


def top_causes(fails: list[dict], n: int = 3) -> list[dict]:
    groups: dict = {}
    for f in fails:
        groups.setdefault(core.signature(f), []).append(f)
    out = []
    for sig, fs in groups.items():
        fs.sort(key=lambda f: f.get("ts") or "")
        ex = fs[-1]
        out.append({"signature": sig, "label": label(sig), "count": len(fs),
                    "sessions": len({f.get("session") for f in fs}),
                    "example": core.cut(core.error_line(ex.get("error", "")), 160)})
    out.sort(key=lambda c: (-c["count"], -c["sessions"], c["signature"]))
    return out[:n]


def _pct(before: float, after: float):
    return None if not before else round(100.0 * (before - after) / before)


def prediction_view(r: dict) -> dict:
    before, exp, after = r.get("before_rate") or 0, r.get("expected_rate") or 0, r.get("after_rate")
    return {"id": r.get("fix_id") or r.get("id"), "title": r.get("title"), "status": r.get("status"),
            "before_rate": r.get("before_rate"), "expected_rate": r.get("expected_rate"), "after_rate": after,
            "after_count": r.get("after_count"), "after_sessions": r.get("after_sessions"), "deadline": r.get("deadline"),
            "final": bool(r.get("final")), "note": r.get("note") or "", "kind": r.get("kind") or "fix", "dropped": bool(r.get("dropped")),
            "p": r.get("p"), "before_count": r.get("before_count"), "before_sessions": r.get("before_sessions"),
            "stops": r.get("stops") or 0, "repeats": r.get("repeats") or 0, "wrong_stops": r.get("wrong_stops") or 0,
            "retire": bool(r.get("retire")),
            "predicted_drop": _pct(before, exp), "measured_drop": _pct(before, after) if after is not None else None}


def build(project: str | None, use_history: bool = False) -> dict:
    fails, sessions, blocked = gather(project, use_history)
    preds = []
    if predict is not None:
        try:
            preds = [prediction_view(r) for r in predict.check(project)]
        except Exception:
            preds = []
    preds = [p for p in preds if p["status"] != "removed"]
    return {"project": project, "days": DAYS, "history": use_history, "failures": len(fails), "sessions": sessions,
            "per100": core.per100(len(fails), sessions) if sessions else 0.0, "blocked": blocked,
            "top_causes": top_causes(fails), "patterns": core.find_patterns(fails),
            "predictions": preds, "receipts": [receipt(p) for p in preds if p["status"] == "hit" and p["final"]]}


def _luck(p) -> str:
    if p is None:
        return "n/a"
    return "under 1%" if p < 0.01 else f"{round(100 * p)}%"


def receipt(p: dict) -> str:
    drop = lambda v: "n/a" if v is None else f"-{v}%" if v >= 0 else f"+{-v}%"
    return "\n".join([
        "+----------------------------------------+",
        f"  Fix: {p['title'] or p['id']}",
        f"  Predicted {drop(p['predicted_drop'])}, measured {drop(p['measured_drop'])}",
        f"  Mistakes per 100 sessions that ran this: {p['before_rate']} -> {p['after_rate']}",
        f"  ({p['before_count']} of {p['before_sessions']} before, {p['after_count']} of {p['after_sessions']} after;"
        f" chance this is luck: {_luck(p['p'])})",
        f"  Get it: {INSTALL_LINE}",
        "+----------------------------------------+"])


def render(r: dict) -> str:
    L = []
    where = "all projects" if not r["project"] else r["project"]
    L.append(f"Agent Checkup for {where}")
    if r["sessions"] == 0 and r["failures"] == 0:
        L.append(f"In the last {r['days']} days: no sessions seen yet."
                 + ("" if r["history"] else " Run with --history to read your past sessions."))
    else:
        L.append(f"In the last {r['days']} days: {r['failures']} failures in {r['sessions']} sessions "
                 f"({r['per100']} per 100 sessions)")
    if r.get("blocked"):
        parts = ", ".join(f"{n} {why}" for why, n in sorted(r["blocked"].items(), key=lambda x: -x[1]))
        L.append(f"Not counted (blocked by you or your setup, not agent mistakes): {sum(r['blocked'].values())} ({parts})")
    if r["top_causes"]:
        L += ["", "Top causes:"]
        for i, c in enumerate(r["top_causes"], 1):
            L.append(f"  {i}. {c['label']}  ({c['count']} times, {c['sessions']} sessions)")
            if c["example"]:
                L.append(f"     e.g. {c['example']}")
    if r["patterns"]:
        L += ["", "Mistakes your agents repeat:"]
        for p in r["patterns"][:5]:
            L.append(f"  {p['id']}: {label(p['signature'])}  ({p['count']} times, {p['sessions']} sessions)")
    if r["predictions"]:
        L += ["", "Predictions:"]
        for p in r["predictions"]:
            name = ("CHECK " if p["kind"] == "check" else "") + f"{p['id']} {p['title'] or ''}".strip()
            if p["after_sessions"]:
                nums = (f"{p['after_rate']} per 100 sessions that ran this ({p['after_count']} of "
                        f"{p['after_sessions']} had the mistake; before: {p['before_count']} of "
                        f"{p['before_sessions']}), promised {p['expected_rate']} or less")
            else:
                nums = f"no session has run this since the fix yet, promised {p['expected_rate']} per 100 or less"
            if p["kind"] == "control":
                L.append(f"  LEFT UNFIXED FOR COMPARISON: {name}: "
                         + (f"{p['after_count']} of {p['after_sessions']} sessions that ran this had the mistake"
                            if p["after_sessions"] else "no session has run this since")
                         + (" (it dropped on its own, so drops elsewhere may be luck too)" if p["dropped"] else ""))
                continue
            if p["status"] == "unclear":
                L.append(f"  UNCLEAR: {name}: {nums}")
                L.append(f"     {p['note']}")
                continue
            if p["status"] == "hit" and p["final"]:
                L.append(f"  HIT: {name}: {nums}; chance this is luck: {_luck(p['p'])}")
            elif p["status"] == "hit":
                L.append(f"  ON TRACK (not final until {(p['deadline'] or '')[:10]}): {name}: {nums}; "
                         f"chance this is luck: {_luck(p['p'])}")
            elif p["status"] == "missed":
                L.append(f"  MISSED: {name}: {nums}")
                L.append(f"     To remove it: /agent-checkup:fix remove {p['id']}")
            else:
                L.append(f"  PENDING: {name}: {nums}; checking until {(p['deadline'] or '')[:10]}"
                         + (f" ({p['note']})" if p["note"] else ""))
    caught = [p for p in r["predictions"] if p["kind"] == "check"]
    if caught:
        L += ["", "Checks (stop a known mistake once, with a hint; they use no context):"]
        for p in caught:
            line = f"  {p['id']}: stopped {p['stops']} time(s) since it started"
            if p["repeats"]:
                line += f"; sent again anyway {p['repeats']} time(s), and {p['wrong_stops']} of those then worked"
            L.append(line)
            if p["retire"]:
                L.append(f"     It never fired. To remove it: /agent-checkup:fix remove {p['id']}")
    if r["receipts"]:
        L += ["", "Fix receipts:"] + [x for rc in r["receipts"] for x in (rc, "")][:-1]
    return "\n".join(L)


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="checkup.py", description="Agent Checkup report")
    ap.add_argument("--history", action="store_true", help="also read past transcripts")
    ap.add_argument("--all", action="store_true", help="all projects, not just this one")
    ap.add_argument("--json", action="store_true", help="machine-readable output")
    ap.add_argument("--project", help="project folder (default: the one you are in)")
    ap.add_argument("--agents", action="store_true", help="one line per agent: this week vs last, alerts, best fix")
    a = ap.parse_args(core.take_data_arg(sys.argv[1:] if argv is None else argv))
    if a.agents:
        import agents
        r = agents.build(a.history)
        print(json.dumps(r, indent=2, ensure_ascii=False) if a.json else agents.render(r))
        return 0
    project = None if a.all else core.project_of(a.project or os.getcwd())
    r = build(project, a.history)
    print(json.dumps(r, indent=2, ensure_ascii=False) if a.json else render(r))
    return 0


if __name__ == "__main__":
    sys.exit(main())
