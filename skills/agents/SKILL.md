---
description: Your agents and agent teams - this week vs last week, which agents are getting worse or making new mistakes, the one fix that would help each most, and how its rules were graded.
argument-hint: "[--history]"
disable-model-invocation: true
allowed-tools: Bash(python3 "${CLAUDE_PLUGIN_ROOT}/scripts/checkup.py" *)
---

Run this command, with the data folder passed as shown (do not set AGENT_CHECKUP_DATA):

```
python3 "${CLAUDE_PLUGIN_ROOT}/scripts/checkup.py" --data "${CLAUDE_PLUGIN_DATA}" --agents $ARGUMENTS
```

Show the scorecard mostly as it is. Then, in one or two plain sentences, name the agents and teams marked `!!` and why (worse
than before, or a new mistake). For an agent with a best fix, say the user can open that folder and run
`/agent-checkup:fix`. If no agents show up, suggest `--history` to read past sessions.
