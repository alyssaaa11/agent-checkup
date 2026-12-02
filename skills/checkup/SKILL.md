---
description: Shows your Agent Checkup report, with the mistakes your agents made in the last 7 days, the top causes, what repeats, and whether past fixes worked.
argument-hint: "[--history] [--all]"
disable-model-invocation: true
allowed-tools: Bash(python3 "${CLAUDE_PLUGIN_ROOT}/scripts/checkup.py" *)
---

Run this command, with the data folder passed as shown (do not set AGENT_CHECKUP_DATA):

```
python3 "${CLAUDE_PLUGIN_ROOT}/scripts/checkup.py" --data "${CLAUDE_PLUGIN_DATA}" $ARGUMENTS
```

For one line per agent (which ones are getting worse), the user can run `/agent-checkup:agents`.

Show the report to the user mostly as it is. Then, in one or two plain sentences, say what stands out. If a mistake repeats, suggest `/agent-checkup:fix` to fix it. If there are no sessions yet, suggest `--history` to read past sessions.
