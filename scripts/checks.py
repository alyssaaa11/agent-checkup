"""Agent Checkup checks: a repeated mistake that shows in the command itself is caught by a hook, not a rule.

A check is a regular expression on one tool's input (for Bash, the command) plus a short hint. When the agent is about to
run a matching call, the PreToolUse hook (guard.py) stops it once and shows the hint. If the agent sends the very same
call again, it goes through, so a wrong match costs one retry and never traps the agent. Checks cost no context: they
are not written into AGENTS.md or CLAUDE.md.

Storage: data_dir()/checks.json = {"checks": [{fix_id, project, tool, pattern, hint, signature, created}]}.
Every stop and every allowed repeat is saved as a "CheckFired" fact, so a check is graded like a rule (see predict.py).
Standard library only; no network.
"""
from __future__ import annotations

import datetime as dt
import hashlib
import os
import re
import sys
sys.dont_write_bytecode = True   # never write .pyc files into the plugin folder

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import core  # noqa: E402

MAX_PATTERN = 300          # long patterns are hard to read and can be slow
MIN_SHARE = 0.9            # a check must match at least 90% of the recorded mistakes
MAX_WRONG_SHARE = 0.1      # at most 1 in 10 matches in past sessions may be commands that worked
MAX_INPUT = 4000           # characters of a tool input that are matched
STATE_HOURS = 24           # a stopped call can be repeated within this time and goes through


def _path():
    return core.data_dir() / "checks.json"


def load() -> list:
    data = core.read_json(_path(), {})
    xs = data.get("checks") if isinstance(data, dict) else None
    return xs if isinstance(xs, list) else []


def _store(xs: list) -> None:
    core.write_json(_path(), {"checks": xs})


def for_project(project: str) -> list:
    return [c for c in load() if c.get("project") == project]


def compile_pattern(pattern: str):
    if not (pattern or "").strip():
        raise ValueError("the check pattern is empty")
    if len(pattern) > MAX_PATTERN:
        raise ValueError(f"the check pattern is longer than {MAX_PATTERN} characters")
    try:
        return re.compile(pattern)
    except re.error as exc:
        raise ValueError(f"the check pattern is not a valid regular expression: {exc}")


def tool_of(signature: str) -> str:
    return (signature.split("|", 1) + [""])[0] or "?"


def matches(rx, tool_input_text: str) -> bool:
    return bool(rx.search((tool_input_text or "")[:MAX_INPUT]))


def evaluate(pattern: str, signature: str, failures: list, uses: list) -> dict:
    """How a pattern would have done on the past: share of this mistake's failures it catches, and how many past
    calls of the same tool it would have stopped although they worked (uses = [(command, failed)])."""
    rx = compile_pattern(pattern)
    mine = [f for f in failures if core.signature(f) == signature]
    caught = [f for f in mine if matches(rx, f.get("command", ""))]
    ok_hits = [c for c, failed in uses if not failed and matches(rx, c)]
    bad_hits = [c for c, failed in uses if failed and matches(rx, c)]
    share = round(len(caught) / len(mine), 2) if mine else 0.0
    stops = len(ok_hits) + max(len(bad_hits), len(caught))
    wrong = round(len(ok_hits) / stops, 2) if stops else 0.0
    good = bool(mine) and share >= MIN_SHARE and wrong <= MAX_WRONG_SHARE
    why = ""
    if not mine:
        why = "no recorded failure has this signature"
    elif share < MIN_SHARE:
        why = f"it catches only {len(caught)} of {len(mine)} recorded mistakes (needs {int(MIN_SHARE * 100)}%)"
    elif wrong > MAX_WRONG_SHARE:
        why = (f"in past sessions it would also have stopped {len(ok_hits)} calls that worked "
               f"({int(wrong * 100)}% of its stops; at most {int(MAX_WRONG_SHARE * 100)}% allowed)")
    return {"pattern": pattern, "tool": tool_of(signature), "mistakes": len(mine), "caught": len(caught),
            "share": share, "past_calls_checked": len(uses), "would_stop_working_calls": len(ok_hits),
            "wrong_share": wrong, "ok": good, "why_not": why,
            "missed_examples": [core.cut(f.get("command", ""), 160) for f in mine if f not in caught][:3],
            "working_examples": [core.cut(core.redact(c), 160) for c in ok_hits][:3]}


def add(project: str, fix_id: str, signature: str, pattern: str, hint: str) -> dict:
    compile_pattern(pattern)
    if not (hint or "").strip():
        raise ValueError("the check hint is empty")
    xs = [c for c in load() if not (c.get("fix_id") == fix_id and c.get("project") == project)]
    rec = {"fix_id": fix_id, "project": project, "tool": tool_of(signature), "pattern": pattern,
           "hint": core.cut(core.redact(hint.strip()), 400), "signature": signature, "created": core.iso()}
    xs.append(rec)
    _store(xs)
    return rec


def remove(project: str, fix_id: str) -> bool:
    xs = load()
    keep = [c for c in xs if not (c.get("fix_id") == fix_id and c.get("project") == project)]
    if len(keep) == len(xs):
        return False
    _store(keep)
    return True


def remove_all(project: str) -> list:
    xs = load()
    gone = [c["fix_id"] for c in xs if c.get("project") == project]
    if gone:
        _store([c for c in xs if c.get("project") != project])
    return gone


# ---------------------------------------------------------------- the hook's decision

MARK = "[agent-checkup check {fid}]"
MARK_RE = re.compile(r"\[agent-checkup check (fx-[0-9a-f]{8})\]")


def reason(fid: str, hint: str) -> str:
    return (MARK.format(fid=fid) + " " + hint.strip()
            + " (Stopped once by Agent Checkup. If this call is right as it is, send it again unchanged and it will run.)")


def _state_path():
    return core.data_dir() / "check_state.json"


def decide(tool: str, tool_input: dict, cwd: str, session, tool_use_id=None, now=None):
    """(None, None) to let the call run; ("deny", reason) to stop it. Saves a CheckFired fact for each match."""
    xs = load()
    if not xs:
        return None, None
    project = core.project_of(cwd or os.getcwd())
    text = core.input_command(tool_input)[:MAX_INPUT]
    if not text:
        return None, None
    for c in xs:
        if c.get("project") != project or c.get("tool") != tool:
            continue
        try:
            rx = re.compile(c.get("pattern") or "")
        except re.error:
            continue
        if not c.get("pattern") or not rx.search(text):
            continue
        t = now or core.now()
        key = hashlib.sha256(f"{session}|{c['fix_id']}|{text}".encode()).hexdigest()[:16]
        state = core.read_json(_state_path(), {})
        state = {k: v for k, v in (state if isinstance(state, dict) else {}).items()
                 if (core.parse_ts(v) or t) > t - dt.timedelta(hours=STATE_HOURS)}
        repeat = key in state
        if not repeat:
            state[key] = core.iso(t)
        core.write_json(_state_path(), state)
        core.append_fact({"ts": core.iso(t), "event": "CheckFired", "fix_id": c["fix_id"], "session": session,
                          "cwd": cwd, "project": project, "tool": tool, "tool_use_id": tool_use_id,
                          "command": core.cut(core.redact(text), 400), "repeat": repeat,
                          "signature": c.get("signature")})
        if repeat:
            return None, None
        return "deny", reason(c["fix_id"], c.get("hint") or "")
    return None, None
