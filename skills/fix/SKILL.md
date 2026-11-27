---
description: Turn your agents' repeated mistakes into short rules in AGENTS.md, with a promise you can check later
argument-hint: "[remove <fix-id> | undo-all]"
disable-model-invocation: true
allowed-tools: Bash(python3 "${CLAUDE_PLUGIN_ROOT}/scripts/fix.py" *)
---

# Agent Checkup: fix

You turn repeated agent mistakes into rules the agent will follow. Nothing is written without the user's yes.
Use plain words and short sentences. Arguments given: `$ARGUMENTS`

## If the argument starts with `remove`
Run `python3 "${CLAUDE_PLUGIN_ROOT}/scripts/fix.py" --data "${CLAUDE_PLUGIN_DATA}" remove <fix-id> --json`
and tell the user the rule is out of AGENTS.md and its promise is marked removed. Stop there.

## If the argument is `undo-all`
Ask the user to confirm first: "This takes every Agent Checkup rule out of AGENTS.md, and the `@AGENTS.md` line from
CLAUDE.md if we added it. Your own lines stay. Go ahead?" On yes run
`python3 "${CLAUDE_PLUGIN_ROOT}/scripts/fix.py" --data "${CLAUDE_PLUGIN_DATA}" undo-all --json`
and report which fixes were removed. Stop there.

## Otherwise: propose and apply
1. Run `python3 "${CLAUDE_PLUGIN_ROOT}/scripts/fix.py" --data "${CLAUDE_PLUGIN_DATA}" propose --history --json`.
   If it prints an `error`, tell the user in one sentence. If `proposals` is empty, say there is no repeated mistake
   without a fix yet and stop. If `history` is `"unavailable"`, say that only live data was used.
2. For each repeated mistake (at most 3, most sessions first), draft ONE short, concrete rule an agent can follow,
   based on the examples. Example: "Before running npm test, run npm install if node_modules is missing."
   Show the user:
   - the mistake in plain words,
   - how often: count and sessions,
   - the rule,
   - the promise: "this error: X → Y per 100 sessions that ran this, within 7 days" (use `before_rate` and
     `expected_rate`).
   Say plainly that the promise counts only sessions that did the same thing (ran the same command), and that a
   verdict needs at least 3 such sessions and a drop too big to be luck.
3. Ask yes or no for each rule (the user may send an edited rule instead). Never write without a yes.
   When there are 2 or more repeated mistakes, also offer to leave ONE of them unfixed for 7 days as a comparison:
   "Many mistakes stop by themselves. If this one drops as much as the fixed ones, the rules get no credit."
   Only with the user's yes, run
   `python3 "${CLAUDE_PLUGIN_ROOT}/scripts/fix.py" --data "${CLAUDE_PLUGIN_DATA}" hold --history --json --signature "<signature>"`.
4. For each yes run
   `python3 "${CLAUDE_PLUGIN_ROOT}/scripts/fix.py" --data "${CLAUDE_PLUGIN_DATA}" apply --history --json --signature "<signature>" --rule "<approved rule>"`
   (add `--expected <rate>` only if the user asked for a different promise). Quote arguments safely.
5. Show the user the AGENTS.md change (the block that was added, and whether the `@AGENTS.md` line was added to
   CLAUDE.md) and the saved prediction (title, before rate, promised rate, deadline). If `prediction` is null, say why
   from `note`.
6. Tell them: `/agent-checkup:checkup` checks the promise later, and a fix that misses can be removed with
   `/agent-checkup:fix remove <fix-id>`.
