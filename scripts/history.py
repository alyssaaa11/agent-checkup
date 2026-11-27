#!/usr/bin/env python3
"""Reads past Claude Code transcripts (read only) into the same failure facts the live hook writes.

Streams each file line by line, skips lines it cannot read, and stores only redacted facts (core.failure_fact).
Cache: data_dir()/history.json = {scanned_at, facts, sessions: {project: [ids]}, session_last: {id: ts}}.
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
    return Path.home() / ".claude" / "projects"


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


def _scan_file(path: Path):
    """Returns (facts, session_id -> (cwd, last_ts)) for one transcript."""
    facts: list[dict] = []
    sessions: dict = {}
    uses: dict = {}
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
            content = msg.get("content") if isinstance(msg, dict) else None
            if not isinstance(content, list):
                continue
            kind = d.get("type")
            for b in content:
                if not isinstance(b, dict):
                    continue
                if kind == "assistant" and b.get("type") == "tool_use" and b.get("id"):
                    uses[b["id"]] = (b.get("name") or "?", _small_input(b.get("input")))
                elif kind == "user" and b.get("type") == "tool_result" and b.get("is_error") is True:
                    name, inp = uses.get(b.get("tool_use_id"), ("?", {}))
                    fact = core.failure_fact(name, inp, _result_text(b.get("content")), ts=ts if isinstance(ts, str) else "",
                                             session=sid, cwd=cwd if isinstance(cwd, str) else "", source="history",
                                             tool_use_id=b.get("tool_use_id"))
                    if core.noise_reason(fact) == "user said no":
                        continue
                    facts.append(fact)
    return facts, sessions


def _scan_full(projects_root: Path):
    facts: list[dict] = []
    by_project: dict = {}
    last: dict = {}
    root = Path(projects_root)
    if not root.is_dir():
        return facts, by_project, last
    for path in sorted(root.rglob("*.jsonl")):
        f, sess = _scan_file(path)
        facts.extend(f)
        for sid, (cwd, ts) in sess.items():
            by_project.setdefault(core.project_of(cwd or ""), set()).add(sid)
            last[sid] = max(last.get(sid, ""), ts)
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
    if isinstance(c, dict) and not refresh:
        at = core.parse_ts(c.get("scanned_at", ""))
        if at and core.now() - at < CACHE_MAX_AGE:
            return c
    facts, by_project, last = _scan_full(projects_root or default_root())
    c = {"scanned_at": core.iso(), "facts": facts, "sessions": {p: sorted(s) for p, s in by_project.items()},
         "session_last": last}
    core.write_json(path, c)
    return c


def session_ids(project: str | None = None, since: dt.datetime | None = None) -> set:
    c = _cache()
    last = c.get("session_last", {})
    pools = [c.get("sessions", {}).get(project, [])] if project else list(c.get("sessions", {}).values())
    return {s for pool in pools for s in pool if _since_ok(last.get(s, ""), since)}


def load(project: str | None = None, since: dt.datetime | None = None):
    """(cached history facts for the project, number of sessions in it)."""
    c = _cache()
    facts = [f for f in c.get("facts", []) if (not project or f.get("project") == project) and _since_ok(f.get("ts", ""), since)]
    return facts, len(session_ids(project, since))


if __name__ == "__main__":
    fs, ids = scan()
    print(f"{len(fs)} failures in {len(ids)} past sessions")
