#!/usr/bin/env python3
"""The PreToolUse hook: stops a call that matches one of your Agent Checkup checks, once, and shows its hint.
Never stops anything else, and never stops the agent when something goes wrong here. No network."""
from __future__ import annotations

import json
import os
import sys
sys.dont_write_bytecode = True   # never write .pyc files into the plugin folder

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))


def main() -> int:
    try:
        data = json.loads(sys.stdin.read() or "{}")
        if data.get("hook_event_name") not in (None, "PreToolUse"):
            return 0
        import checks
        decision, why = checks.decide(data.get("tool_name") or "?", data.get("tool_input") or {},
                                      data.get("cwd") or os.getcwd(), data.get("session_id"), data.get("tool_use_id"))
        if decision == "deny":
            print(json.dumps({"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": "deny",
                                                     "permissionDecisionReason": why}}))
    except Exception:  # a broken check must never stop the agent
        pass
    return 0


if __name__ == "__main__":
    sys.exit(main())
