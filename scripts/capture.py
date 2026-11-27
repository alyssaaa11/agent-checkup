#!/usr/bin/env python3
"""The hook: saves each tool failure, compaction and session end as one redacted JSON line. Never blocks the agent."""
from __future__ import annotations

import json
import os
import sys
sys.dont_write_bytecode = True   # never write .pyc files into the plugin folder

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import core  # noqa: E402


def main() -> int:
    try:
        data = json.loads(sys.stdin.read() or "{}")
        event = data.get("hook_event_name") or ""
        cwd = data.get("cwd") or os.getcwd()
        session = data.get("session_id")
        if event == "PostToolUseFailure":
            fact = core.failure_fact(data.get("tool_name") or "?", data.get("tool_input") or {}, data.get("error") or "",
                                     ts=core.iso(), session=session, cwd=cwd, interrupt=bool(data.get("is_interrupt")),
                                     tool_use_id=data.get("tool_use_id"))
        elif event == "PostCompact":
            fact = {"ts": core.iso(), "event": event, "session": session, "cwd": cwd, "project": core.project_of(cwd),
                    "trigger": data.get("trigger")}   # the summary text is not kept: it can hold private work
        elif event == "SessionEnd":
            fact = {"ts": core.iso(), "event": event, "session": session, "cwd": cwd, "project": core.project_of(cwd),
                    "reason": data.get("reason")}
        else:
            return 0
        core.append_fact(fact)
    except Exception:  # a logging hook must never disturb the agent
        pass
    return 0


if __name__ == "__main__":
    sys.exit(main())
