"""Agent Checkup predictions: every fix promises a number, the next checkup checks it.

Storage: data_dir()/predictions.json = {"predictions": [...]}. Written atomically (core.write_json).

How a prediction is measured (live hook facts only, from `created` up to `now`, in the record's project):
- after_count    = real failures (core.real_failures: noise such as interrupts is dropped) whose core.signature is in
                   the record's signatures.
- after_sessions = distinct session ids among ALL those facts. Facts without a session id count for nothing, and no
                   facts at all = 0 sessions (never 1), so "no data" can never look like a hit.
- after_rate     = core.per100(after_count, after_sessions); None while after_sessions is 0.

Verdict. "missed" and "removed" are final. A "hit" reached before the deadline is early: it is measured again at
every check until the deadline, so failures that come back later turn it into "missed". Only a hit measured at or
after the deadline is final (`final: true`).
- hit:     after_sessions >= needed_sessions (at least min_sessions, and enough that ~3 failures would show at the
           old rate; also after the deadline) AND after_rate <= expected_rate
- missed:  deadline passed AND after_sessions >= 1 AND after_rate > expected_rate
- pending: everything else, with a plain-words `note`:
    deadline passed, 0 sessions  -> "no sessions since the fix"
    fewer than min_sessions      -> "not enough sessions yet (n of 3)"
So a fix is never called a hit on zero evidence, even after the deadline.

CLI (for debugging): predict.py check [--project P] [--json] | predict.py list [--json]
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import sys
sys.dont_write_bytecode = True   # never write .pyc files into the plugin folder

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import core  # noqa: E402


def _path():
    return core.data_dir() / "predictions.json"


def _load() -> list:
    data = core.read_json(_path(), {})
    recs = data.get("predictions") if isinstance(data, dict) else None
    return recs if isinstance(recs, list) else []


def _store(recs: list) -> None:
    core.write_json(_path(), {"predictions": recs})


def save(project, fix_id, title, signatures, rule, before_count, before_sessions, expected_rate, days=7,
         now: dt.datetime | None = None) -> dict:
    """Saves a pending prediction. Saving the same fix_id again replaces its earlier (not removed) record;
    removed records stay as history."""
    t = now or core.now()
    recs = _load()
    removed_before = [r for r in recs if r.get("fix_id") == fix_id and r.get("status") == "removed"]
    recs = [r for r in recs if not (r.get("fix_id") == fix_id and r.get("status") != "removed")]
    rid = "pr-" + fix_id + (f"-{len(removed_before) + 1}" if removed_before else "")
    rec = {"id": rid, "project": project, "fix_id": fix_id, "title": title, "signatures": list(signatures),
           "rule": rule, "created": core.iso(t), "deadline": core.iso(t + dt.timedelta(days=days)),
           "before_rate": core.per100(before_count, before_sessions), "before_count": before_count,
           "before_sessions": before_sessions, "expected_rate": expected_rate, "status": "pending",
           "checked": None, "after_rate": None, "after_count": 0, "after_sessions": 0}
    recs.append(rec)
    _store(recs)
    return rec


def needed_sessions(rec: dict, min_sessions: int = 3, cap: int = 50) -> int:
    """Sessions needed before a hit can be called: enough that, at the old rate, about 3 of these failures would have
    shown up. A few quiet sessions never prove a fix (old rate 50 per 100 -> 6 sessions; 10 per 100 -> 30)."""
    before = rec.get("before_rate") or 0
    need = -(-300 // before) if before > 0 else min_sessions
    return int(max(min_sessions, min(cap, need)))


def _measure(rec: dict, now: dt.datetime, min_sessions: int) -> None:
    created = core.parse_ts(rec.get("created", ""))
    deadline = core.parse_ts(rec.get("deadline", ""))
    facts = core.load_facts(since=created, until=now, project=rec.get("project")) if created else []
    sigs = set(rec.get("signatures") or [])
    count = sum(1 for f in core.real_failures(facts) if core.signature(f) in sigs)
    n = len({f.get("session") for f in facts if f.get("session")})
    rate = core.per100(count, n) if n else None
    passed = bool(deadline and now >= deadline)
    need = needed_sessions(rec, min_sessions)
    expected = rec.get("expected_rate") or 0
    note = ""
    status = "pending"
    if n >= need and rate <= expected:
        status = "hit"
    elif passed and n >= 1 and rate > expected:
        status = "missed"
    elif passed and n == 0:
        note = "no sessions since the fix"
    else:
        note = f"not enough sessions yet ({n} of {need})"
    if status == "hit" and not passed:
        note = "early result: checked again until " + (rec.get("deadline") or "")[:10]
    rec.update(status=status, checked=core.iso(now), after_rate=rate, after_count=count, after_sessions=n, note=note,
               final=status in ("hit", "missed") and passed or status == "missed")


def check(project: str | None = None, now: dt.datetime | None = None, min_sessions: int = 3) -> list:
    """Measures every pending prediction (of `project`, or all) and saves the result.
    Returns every record for the project, newest first."""
    t = now or core.now()
    recs = _load()
    for r in recs:
        live = r.get("status") == "pending" or (r.get("status") == "hit" and not r.get("final"))
        if live and (project is None or r.get("project") == project):
            _measure(r, t, min_sessions)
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
         f"was {r.get('before_rate')}, now {ar} ({r.get('after_count', 0)} in {r.get('after_sessions', 0)} sessions)")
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
