"""Agent Checkup predictions: every fix promises a number, later checkups test it honestly.

Storage: data_dir()/predictions.json = {"predictions": [...]}. Written atomically (core.write_json).

What is counted (sessions, from past transcripts plus the live hook):
- A session had a CHANCE to make the mistake if the agent did the same thing in it (same tool and command head,
  e.g. `Bash|npm test`), whether it failed or not. Sessions that never did it say nothing about the rule.
- A session HAD the mistake if a real failure (noise such as interrupts dropped) carries one of the signatures.
- before = sessions started in the 30 days before the fix; after = sessions started after the fix (an agent reads
  AGENTS.md when its session starts).
  before_rate / after_rate = mistake sessions per 100 chance sessions.

Verdict (core.fisher_lower = the chance that a rule that changed nothing would look at least this good):
- hit:     at least MIN_CHANCES chance sessions after the fix, chance-of-luck p < 0.05, after_rate <= expected,
           AND no side effect, AND no unfixed comparison mistake dropped just as much. Early hits (before the
           deadline) are re-checked until the deadline; a hit at or after it is final.
- unclear: a hit on the numbers, but (a) a mistake left unfixed for comparison also dropped (p < 0.05), so the drop
           may not be the rule; or (b) other failures or tokens per session rose 20%+. Re-checked until the deadline.
- missed:  deadline passed, enough chances, after_rate > expected. Final.
- pending: too few chances, or the drop could still be luck. A note says which.
- control: a repeated mistake the user chose to leave unfixed for comparison (no rule). Measured the same way.
- removed: final.

CLI (for debugging): predict.py check [--project P] [--json] | predict.py list [--json]
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import statistics
import sys
sys.dont_write_bytecode = True   # never write .pyc files into the plugin folder

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import core  # noqa: E402

try:
    from checks import MARK_RE as CHECK_MARK
except Exception:  # pragma: no cover
    import re as _re
    CHECK_MARK = _re.compile(r"\[agent-checkup check (fx-[0-9a-f]{8})\]")

try:
    import history  # past transcripts: who had a chance to make the mistake
except Exception:  # pragma: no cover - the plugin still works on live facts alone
    history = None

MIN_CHANCES = 3
WRONG_STOPS = 0.2      # a check whose stops were not needed more than 1 time in 5 is unclear
RETIRE_CHANCES = 30    # a check that never fired in this many sessions that did the thing can go
ALPHA = 0.05
BEFORE_DAYS = 30
SIDE_EFFECT = 1.2      # 20% worse
SIDE_MIN_SESSIONS = 5


def _path():
    return core.data_dir() / "predictions.json"


def _load() -> list:
    data = core.read_json(_path(), {})
    recs = data.get("predictions") if isinstance(data, dict) else None
    return recs if isinstance(recs, list) else []


def _store(recs: list) -> None:
    core.write_json(_path(), {"predictions": recs})


# ---------------------------------------------------------------- what happened in each session

def _sessions(project: str) -> dict:
    """{session id: {first, uses:set, tokens, fails:[facts]}} from transcripts and the live hook."""
    table: dict = {}
    hfacts: list = []
    if history is not None:
        try:
            for sid, i in history.session_table(project).items():
                table[sid] = {"first": i.get("first") or i.get("last") or "", "uses": set(i.get("uses") or ()),
                              "tokens": int(i.get("tokens") or 0), "fails": [], "transcript": True}
            hfacts = history.all_facts(project)
        except Exception as exc:
            sys.stderr.write("history unavailable: %s\n" % exc)
    seen: set = set()
    for f in core.load_facts(project=project) + hfacts:
        sid = f.get("session")
        if not sid:
            continue
        fired = _fired(f)
        tid = f.get("tool_use_id")
        key = (tid, "fire" if fired else f.get("event"))   # a repeat that ran and then failed is both
        if tid and key in seen:
            continue
        if tid:
            seen.add(key)
        s = table.setdefault(sid, {"first": "", "uses": set(), "tokens": 0, "fails": [], "transcript": False})
        s.setdefault("fires", [])
        s.setdefault("failed_tids", set())
        ts = f.get("ts") or ""
        if ts and (not s["first"] or ts < s["first"]):
            s["first"] = ts
        if fired:
            s["uses"].add(core.use_key(f.get("tool"), f.get("command", "")))
            s["fires"].append((fired, bool(f.get("repeat")), tid))
        elif f.get("event") == "PostToolUseFailure":
            s["uses"].add(core.use_key(f.get("tool"), f.get("command", "")))
            if tid:
                s["failed_tids"].add(tid)
            if not core.noise_reason(f):
                s["fails"].append(f)
    return table


def _fired(f: dict):
    """The check id a fact shows firing: a live CheckFired fact, or a transcript result carrying the check's mark."""
    if f.get("event") == "CheckFired":
        return f.get("fix_id")
    if f.get("event") == "PostToolUseFailure":
        m = CHECK_MARK.search(f.get("error") or "")
        return m.group(1) if m else None
    return None


def window(table: dict, sigs, start, end, check_id: str | None = None) -> dict:
    """Counts for sessions that started in [start, end). With check_id, also how often that check fired:
    stops (calls it stopped), repeats (stopped calls the agent sent again, which then ran) and wrong (repeats that
    then worked, so the stop was not needed)."""
    sigs = set(sigs)
    keys = {core.sig_use_key(s) for s in sigs}
    chance = mistake = 0
    stops = repeats = wrong = 0
    others, tokens = [], []
    for s in table.values():
        t = core.parse_ts(s["first"])
        if t is None or (start and t < start) or (end and t >= end):
            continue
        had = any(core.signature(f) in sigs for f in s["fails"])
        mine = [x for x in s.get("fires", []) if check_id and x[0] == check_id]
        stops += sum(1 for x in mine if not x[1])
        repeats += sum(1 for x in mine if x[1])
        wrong += sum(1 for x in mine if x[1] and x[2] and x[2] not in s.get("failed_tids", ()))
        if had or mine or (s["uses"] & keys):
            chance += 1
            mistake += int(had)
        others.append(sum(1 for f in s["fails"] if core.signature(f) not in sigs))
        if s["transcript"]:
            tokens.append(s["tokens"])
    return {"chances": chance, "mistakes": mistake, "sessions": len(others), "stops": stops, "repeats": repeats,
            "wrong": wrong,
            "other_failures": round(statistics.mean(others), 2) if others else None,
            "tokens": int(statistics.median(tokens)) if len(tokens) else None, "token_sessions": len(tokens)}


def decide(k1: int, n1: int, k2: int, n2: int, expected: float, passed: bool, min_chances: int = MIN_CHANCES):
    """(status, note, p). Pure numbers, no files: also used by the 'rule does nothing' simulation test."""
    p = core.fisher_lower(k1, n1, k2, n2)
    rate = core.per100(k2, n2) if n2 else None
    if n2 >= min_chances and p < ALPHA and rate <= expected:
        return "hit", "", p
    if passed and n2 >= min_chances and rate > expected:
        return "missed", "", p
    if n2 < min_chances:
        if passed and n2 == 0:
            return "pending", "no session had a chance to make this mistake since the fix", p
        return "pending", f"not enough chances yet ({n2} of {min_chances} sessions did this since the fix)", p
    return "pending", f"the drop could still be luck ({round(100 * p)}% chance); checking again", p


# ---------------------------------------------------------------- save, hold, check

def before_stats(project: str, signatures, now: dt.datetime | None = None) -> dict:
    t = now or core.now()
    return window(_sessions(project), signatures, t - dt.timedelta(days=BEFORE_DAYS), t)


def save(project, fix_id, title, signatures, rule, before_count, before_sessions, expected_rate=None, days=7,
         now: dt.datetime | None = None, kind: str = "fix") -> dict:
    """Saves a pending prediction (kind "fix") or a comparison mistake left unfixed (kind "control").
    Before numbers come from the transcripts; `before_count`/`before_sessions` are used only when no session
    shows a chance (no transcripts). Saving the same fix_id again replaces its earlier, not removed, record."""
    t = now or core.now()
    b = before_stats(project, signatures, t)
    k1, n1 = b["mistakes"], b["chances"]
    if n1 == 0:
        n1 = int(before_sessions or 0)
        k1 = min(int(before_count or 0), n1)
    before_rate = core.per100(k1, n1)
    if expected_rate is None:
        expected_rate = round(before_rate * 0.2, 2)
    recs = _load()
    removed_before = [r for r in recs if r.get("fix_id") == fix_id and r.get("status") == "removed"]
    recs = [r for r in recs if not (r.get("fix_id") == fix_id and r.get("status") != "removed")]
    rid = "pr-" + fix_id + (f"-{len(removed_before) + 1}" if removed_before else "")
    rec = {"id": rid, "kind": kind, "project": project, "fix_id": fix_id, "title": title,
           "signatures": list(signatures), "rule": rule if kind in ("fix", "check") else "",
           "created": core.iso(t), "deadline": core.iso(t + dt.timedelta(days=days)),
           "before_rate": before_rate, "before_count": k1, "before_sessions": n1,
           "before_other_failures": b["other_failures"], "before_tokens": b["tokens"],
           "before_all_sessions": b["sessions"], "before_token_sessions": b["token_sessions"],
           "expected_rate": expected_rate if kind != "control" else None,
           "status": "control" if kind == "control" else "pending", "checked": None, "after_rate": None,
           "after_count": 0, "after_sessions": 0, "p": None, "note": ""}
    recs.append(rec)
    _store(recs)
    return rec


def hold(project, fix_id, title, signatures, days=7, now=None) -> dict:
    """Leaves a repeated mistake unfixed on purpose, as the comparison for the fixes (with the user's yes)."""
    return save(project, fix_id, title, signatures, "", 0, 0, None, days=days, now=now, kind="control")


def needed_sessions(rec: dict, min_sessions: int = MIN_CHANCES, cap: int = 50) -> int:
    """Kept for callers of v0.1: the floor of chance sessions before any verdict."""
    return min_sessions


def _side_effects(rec: dict, a: dict) -> list:
    out = []
    bo, ao = rec.get("before_other_failures"), a["other_failures"]
    if (bo is not None and ao is not None and (rec.get("before_all_sessions") or 0) >= SIDE_MIN_SESSIONS
            and a["sessions"] >= SIDE_MIN_SESSIONS and ao > max(bo * SIDE_EFFECT, bo + 0.2)):
        out.append(f"other failures per session rose from {bo} to {ao}")
    bt, at = rec.get("before_tokens"), a["tokens"]
    if (bt and at and (rec.get("before_token_sessions") or 0) >= SIDE_MIN_SESSIONS
            and a["token_sessions"] >= SIDE_MIN_SESSIONS and at > bt * SIDE_EFFECT):
        out.append(f"tokens per session rose from {bt} to {at}")
    return out


def _measure(rec: dict, table: dict, now: dt.datetime, min_chances: int) -> dict:
    created = core.parse_ts(rec.get("created", ""))
    deadline = core.parse_ts(rec.get("deadline", ""))
    cid = rec.get("fix_id") if rec.get("kind") == "check" else None
    a = window(table, rec.get("signatures") or [], created, now, cid) if created else window({}, [], None, None)
    k2, n2 = a["mistakes"], a["chances"]
    passed = bool(deadline and now >= deadline)
    rec.update(checked=core.iso(now), after_rate=core.per100(k2, n2) if n2 else None, after_count=k2,
               after_sessions=n2, after_other_failures=a["other_failures"], after_tokens=a["tokens"])
    if rec.get("kind") == "control":
        rec["p"] = core.fisher_lower(rec.get("before_count") or 0, rec.get("before_sessions") or 0, k2, n2)
        rec["dropped"] = n2 >= min_chances and rec["p"] < ALPHA
        return a
    status, note, p = decide(rec.get("before_count") or 0, rec.get("before_sessions") or 0, k2, n2,
                             rec.get("expected_rate") or 0, passed, min_chances)
    rec.update(status=status, note=note, p=round(p, 4), side_effects=_side_effects(rec, a) if status == "hit" else [])
    if cid:
        rec.update(stops=a["stops"], repeats=a["repeats"], wrong_stops=a["wrong"],
                   retire=a["stops"] == 0 and n2 >= RETIRE_CHANCES)
        if a["stops"] and a["wrong"] / a["stops"] > WRONG_STOPS:
            rec["side_effects"] = rec.get("side_effects", []) + [
                f"it stopped {a['wrong']} of {a['stops']} calls that then worked when sent again"]
            if status == "pending":   # a hit with this side effect becomes unclear in _judge_against_controls
                rec["note"] = (rec["note"] + "; " if rec["note"] else "") + rec["side_effects"][-1]
    return a


def _judge_against_controls(rec: dict, controls: list) -> None:
    if rec.get("status") != "hit":
        return
    usable = [c for c in controls if (c.get("after_sessions") or 0) >= MIN_CHANCES]
    dropped = [c for c in usable if c.get("dropped")]
    if rec.get("side_effects"):
        rec["status"], rec["note"] = "unclear", "the mistake dropped, but " + "; ".join(rec["side_effects"])
    elif dropped:
        rec["status"] = "unclear"
        rec["note"] = (f"{len(dropped)} of {len(usable)} mistakes left unfixed for comparison dropped too, "
                       "so the drop may not be the rule")
    elif usable:
        rec["note"] = f"checked against {len(usable)} unfixed mistake(s), which did not drop"
    else:
        rec["note"] = "no unfixed mistake kept for comparison"


def check(project: str | None = None, now: dt.datetime | None = None, min_sessions: int = MIN_CHANCES) -> list:
    """Measures every live prediction (of `project`, or all) and saves the result.
    Returns every record for the project, newest first."""
    t = now or core.now()
    recs = _load()
    tables: dict = {}
    by_project: dict = {}
    for r in recs:
        if project is not None and r.get("project") != project:
            continue
        live = (r.get("status") in ("pending", "control", "unclear")
                or (r.get("status") == "hit" and not r.get("final")))
        if not live:
            continue
        proj = r.get("project")
        if proj not in tables:
            tables[proj] = _sessions(proj)
        _measure(r, tables[proj], t, min_sessions)
        by_project.setdefault(proj, []).append(r)
    for proj, rs in by_project.items():
        controls = [r for r in rs if r.get("kind") == "control"]
        for r in rs:
            if r.get("kind") != "control":
                _judge_against_controls(r, controls)
                passed = bool(core.parse_ts(r.get("deadline", "")) and t >= core.parse_ts(r["deadline"]))
                if r["status"] == "hit" and not passed:
                    r["note"] = ("early result: checked again until " + (r.get("deadline") or "")[:10]
                                 + "; " + r["note"])
                r["final"] = r["status"] == "missed" or (r["status"] == "hit" and passed)
                if r.get("retire"):
                    r["note"] = f"never fired in {r.get('after_sessions')} sessions that did this; it can be removed"
    _store(recs)
    out = [r for r in recs if project is None or r.get("project") == project]
    return sorted(out, key=lambda r: r.get("created") or "", reverse=True)


def mark_removed(fix_id: str) -> dict | None:
    """Marks the live (not yet removed) record of this fix as removed. None if there is none."""
    recs = _load()
    for r in reversed(recs):
        if r.get("fix_id") == fix_id and r.get("status") != "removed":
            r["status"] = "removed"
            r["note"] = "removed"
            _store(recs)
            return r
    return None


def _line(r: dict) -> str:
    ar = "-" if r.get("after_rate") is None else r["after_rate"]
    s = (f"{r['id']}  {r['status']:<8} {r.get('title', '')}  expected {r.get('expected_rate')} per 100, "
         f"was {r.get('before_rate')}, now {ar} ({r.get('after_count', 0)} of {r.get('after_sessions', 0)} sessions)")
    return s + (f"  [{r['note']}]" if r.get("note") else "")


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="Agent Checkup predictions")
    sub = ap.add_subparsers(dest="cmd", required=True)
    c = sub.add_parser("check")
    c.add_argument("--project")
    c.add_argument("--json", action="store_true")
    l = sub.add_parser("list")
    l.add_argument("--json", action="store_true")
    a = ap.parse_args(core.take_data_arg(sys.argv[1:] if argv is None else argv))
    recs = check(a.project) if a.cmd == "check" else _load()
    if a.json:
        print(json.dumps(recs, indent=2, ensure_ascii=False))
    else:
        print("\n".join(_line(r) for r in recs) or "No predictions yet.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
