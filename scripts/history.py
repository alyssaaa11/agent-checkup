#!/usr/bin/env python3
"""Reads past Claude Code transcripts (read only) into the same failure facts the live hook writes.

Streams each file line by line, skips lines it cannot read, and stores only redacted facts (core.failure_fact).
Cache: data_dir()/history.json = {scanned_at, facts, sessions: {project: [ids]}, session_last: {id: ts},
        session_info: {id: {project, cwd, first, last, uses: ["tool|head", ...], tokens}}}.
`uses` (what the agent did, failed or not) tells whether a session had a chance to make a mistake; `tokens`
is the session's input + output + cache tokens, for the side-effect check.
"""
from __future__ import annotations

import datetime as dt
import json
import os
import sys
sys.dont_write_bytecode = True   # never write .pyc files into the plugin folder
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import core  # noqa: E402

CACHE_MAX_AGE = dt.timedelta(hours=1)


def default_root() -> Path:
    env = os.environ.get("AGENT_CHECKUP_PROJECTS")   # tests point this at fake transcripts
    return Path(env) if env else Path.home() / ".claude" / "projects"


def _result_text(content) -> str:
    """tool_result content is a string, or a list of {"type":"text","text"} blocks."""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts = []
        for b in content:
            if isinstance(b, dict) and isinstance(b.get("text"), str):
                parts.append(b["text"])
            elif isinstance(b, str):
                parts.append(b)
        return "\n".join(parts)
    return ""


def _small_input(inp) -> dict:
    """Keeps what failure_fact needs without holding huge inputs (a Write of a whole file) in memory."""
    if not isinstance(inp, dict):
        return {}
    try:
        if len(json.dumps(inp)) <= 2000:
            return inp
    except (TypeError, ValueError):
        return {}
    return {k: (core.redact(v)[:500] if isinstance(v, str) else v) for k, v in list(inp.items())[:6]
            if isinstance(v, (str, int, float, bool))}


def _tokens(msg) -> int:
    u = msg.get("usage") if isinstance(msg, dict) else None
    if not isinstance(u, dict):
        return 0
    return sum(int(u.get(k) or 0) for k in ("input_tokens", "output_tokens", "cache_creation_input_tokens",
                                             "cache_read_input_tokens") if isinstance(u.get(k), (int, float)))


def _scan_file(path: Path, info: dict | None = None):
    """Returns (facts, session_id -> (cwd, last_ts)) for one transcript. Fills `info` with each session's first
    timestamp, the tool|head keys it used and its tokens."""
    facts: list[dict] = []
    sessions: dict = {}
    uses: dict = {}
    info = {} if info is None else info
    try:
        fh = open(path, "r", errors="replace")
    except OSError:
        return facts, sessions
    with fh:
        for line in fh:
            if '"' not in line:
                continue
            try:
                d = json.loads(line)
            except ValueError:
                continue
            if not isinstance(d, dict):
                continue
            sid, cwd, ts = d.get("sessionId"), d.get("cwd"), d.get("timestamp")
            if isinstance(sid, str) and sid:
                old = sessions.get(sid, (None, ""))
                sessions[sid] = (old[0] or (cwd if isinstance(cwd, str) else None),
                                 max(old[1], ts) if isinstance(ts, str) else old[1])
            msg = d.get("message")
            si = None
            if isinstance(sid, str) and sid:
                si = info.setdefault(sid, {"first": "", "uses": set(), "tokens": 0, "msg_ids": set()})
                if isinstance(ts, str) and ts and (not si["first"] or ts < si["first"]):
                    si["first"] = ts
                if d.get("type") == "assistant" and isinstance(msg, dict):
                    mid = msg.get("id") or d.get("uuid")
                    if mid not in si["msg_ids"]:          # one API reply can span several transcript lines
                        si["msg_ids"].add(mid)
                        si["tokens"] += _tokens(msg)
            content = msg.get("content") if isinstance(msg, dict) else None
            if not isinstance(content, list):
                continue
            kind = d.get("type")
            for b in content:
                if not isinstance(b, dict):
                    continue
                if kind == "assistant" and b.get("type") == "tool_use" and b.get("id"):
                    uses[b["id"]] = (b.get("name") or "?", _small_input(b.get("input")))
                    if si is not None:
                        si["uses"].add(core.use_key(b.get("name") or "?", core.input_command(uses[b["id"]][1])))
                elif kind == "user" and b.get("type") == "tool_result" and b.get("is_error") is True:
                    name, inp = uses.get(b.get("tool_use_id"), ("?", {}))
                    fact = core.failure_fact(name, inp, _result_text(b.get("content")), ts=ts if isinstance(ts, str) else "",
                                             session=sid, cwd=cwd if isinstance(cwd, str) else "", source="history",
                                             tool_use_id=b.get("tool_use_id"))
                    if core.noise_reason(fact) == "user said no":
                        continue
                    facts.append(fact)
    return facts, sessions


def _scan_full(projects_root: Path, info: dict | None = None):
    facts: list[dict] = []
    by_project: dict = {}
    last: dict = {}
    info = {} if info is None else info
    root = Path(projects_root)
    if not root.is_dir():
        return facts, by_project, last
    for path in sorted(root.rglob("*.jsonl")):
        f, sess = _scan_file(path, info)
        facts.extend(f)
        for sid, (cwd, ts) in sess.items():
            proj = core.project_of(cwd or "")
            by_project.setdefault(proj, set()).add(sid)
            last[sid] = max(last.get(sid, ""), ts)
            si = info.setdefault(sid, {"first": "", "uses": set(), "tokens": 0, "msg_ids": set()})
            si["project"] = proj
            si["cwd"] = cwd or ""
    return facts, by_project, last


def _since_ok(ts: str, since) -> bool:
    if since is None:
        return True
    t = core.parse_ts(ts)
    return t is not None and t >= since


def scan(projects_root: Path | None = None, since: dt.datetime | None = None):
    """(failure facts, session ids). With `since`, only facts and sessions active at or after it."""
    facts, by_project, last = _scan_full(projects_root or default_root())
    facts = [f for f in facts if _since_ok(f.get("ts", ""), since)]
    ids = {s for ids in by_project.values() for s in ids if _since_ok(last.get(s, ""), since)}
    return facts, ids


def _cache(projects_root: Path | None = None, refresh: bool = False) -> dict:
    path = core.data_dir() / "history.json"
    c = core.read_json(path, None)
    if os.environ.get("AGENT_CHECKUP_NO_CACHE"):   # tests: always read the transcripts again
        refresh = True
    if isinstance(c, dict) and not refresh:
        at = core.parse_ts(c.get("scanned_at", ""))
        if at and core.now() - at < CACHE_MAX_AGE:
            return c
    info: dict = {}
    facts, by_project, last = _scan_full(projects_root or default_root(), info)
    c = {"scanned_at": core.iso(), "facts": facts, "sessions": {p: sorted(s) for p, s in by_project.items()},
         "session_last": last,
         "session_info": {sid: {"project": i.get("project"), "cwd": i.get("cwd", ""), "first": i.get("first", ""), "last": last.get(sid, ""),
                                "uses": sorted(i.get("uses", ())), "tokens": i.get("tokens", 0)}
                          for sid, i in info.items() if i.get("project")}}
    core.write_json(path, c)
    return c


def session_ids(project: str | None = None, since: dt.datetime | None = None) -> set:
    c = _cache()
    last = c.get("session_last", {})
    pools = [c.get("sessions", {}).get(project, [])] if project else list(c.get("sessions", {}).values())
    return {s for pool in pools for s in pool if _since_ok(last.get(s, ""), since)}


def session_table(project: str | None = None, refresh: bool = False) -> dict:
    """{session id: {project, cwd, first, last, uses, tokens}} from past transcripts (the cache, rebuilt after 1 h)."""
    c = _cache(refresh=refresh)
    if "session_info" not in c or any("cwd" not in i for i in c["session_info"].values()):   # an older cache
        c = _cache(refresh=True)
    return {sid: i for sid, i in c.get("session_info", {}).items() if not project or i.get("project") == project}


def all_facts(project: str | None = None) -> list:
    c = _cache()
    return [f for f in c.get("facts", []) if not project or f.get("project") == project]


def load(project: str | None = None, since: dt.datetime | None = None):
    """(cached history facts for the project, number of sessions in it)."""
    c = _cache()
    facts = [f for f in c.get("facts", []) if (not project or f.get("project") == project) and _since_ok(f.get("ts", ""), since)]
    return facts, len(session_ids(project, since))


if __name__ == "__main__":
    fs, ids = scan()
    print(f"{len(fs)} failures in {len(ids)} past sessions")
