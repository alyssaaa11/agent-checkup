---
description: Fix your agents' repeated mistakes - a check that catches the bad call when it can be spotted, otherwise a short rule in AGENTS.md - each with a promise you can check later
argument-hint: "[remove <fix-id> | undo-all]"
disable-model-invocation: true
allowed-tools: Bash(python3 "${CLAUDE_PLUGIN_ROOT}/scripts/fix.py" *)
---

# Agent Checkup: fix

You turn repeated agent mistakes into fixes. Nothing is written without the user's yes.
Use plain words and short sentences. Arguments given: `$ARGUMENTS`

There are two kinds of fix. Prefer a check.
- **Check**: when the mistake can be spotted in the call itself (the command, file path or URL), a hook stops that call
  once and shows the agent a short hint. It costs no context, because it is not in AGENTS.md. If the agent sends the
  same call again unchanged, it runs, so a wrong match only costs one retry.
- **Rule**: a short line in AGENTS.md, for mistakes a pattern can't spot (judgment, order of steps). Every rule is read
  on every turn, so a project keeps at most `rule_cap` (12) of them.

## If the argument starts with `remove`
Run `python3 "${CLAUDE_PLUGIN_ROOT}/scripts/fix.py" --data "${CLAUDE_PLUGIN_DATA}" remove <fix-id> --json`
and tell the user the check or rule is gone (`kind` says which) and its promise is marked removed. Stop there.

## If the argument is `undo-all`
Ask the user to confirm first: "This turns off every Agent Checkup check in this project and takes every Agent Checkup
rule out of AGENTS.md, and the `@AGENTS.md` line from CLAUDE.md if we added it. Your own lines stay. Go ahead?" On yes run
`python3 "${CLAUDE_PLUGIN_ROOT}/scripts/fix.py" --data "${CLAUDE_PLUGIN_DATA}" undo-all --json`
and report which rules (`removed`) and checks (`removed_checks`) were removed. Stop there.

## Otherwise: propose and apply
1. Run `python3 "${CLAUDE_PLUGIN_ROOT}/scripts/fix.py" --data "${CLAUDE_PLUGIN_DATA}" propose --history --json`.
   If it prints an `error`, tell the user in one sentence. If `proposals` is empty, say there is no repeated mistake
   without a fix yet and stop. If `history` is `"unavailable"`, say that only live data was used.
2. For each repeated mistake (at most 3, most sessions first), look at the examples and first try a check:
   - Write a Python regular expression that matches the bad calls of this tool (`tool`) and not the good ones, e.g.
     `(^|[;&|]\s*)pip3? install\b` when the project installs with uv. Keep it short and specific.
   - Test it: `python3 "${CLAUDE_PLUGIN_ROOT}/scripts/fix.py" --data "${CLAUDE_PLUGIN_DATA}" test-check --history --json --signature "<signature>" --pattern "<regex>"`.
     It reports how many recorded mistakes it catches (`share`) and how many past calls that worked it would have
     stopped (`would_stop_working_calls`, `working_examples`). `ok` true means it catches at least 90% and at most 1
     in 10 of its stops would have been wrong. You may refine the pattern up to 2 more times using
     `missed_examples` and `working_examples`.
   - Then write the hint the agent will see: one sentence saying what to do instead, e.g. "This project uses uv: run uv add
     <package> instead of pip install."
   - If no pattern gets `ok`, use a rule: ONE short, concrete sentence an agent can follow, e.g. "Before running npm
     test, run npm install if node_modules is missing." If `rules_left` is 0, say a rule can't be added until one is
     removed, and suggest removing the one that worked least.
3. Show the user, for each mistake:
   - the mistake in plain words, and how often (count and sessions),
   - the fix: either "check: stops calls matching `<regex>` once and says: <hint>" with its test numbers (catches X of
     Y recorded mistakes; would have stopped Z of N past calls that worked), or "rule: <rule>" and why a check didn't
     fit,
   - the promise: "this error: X -> Y per 100 sessions that ran this, within 7 days" (use `before_rate` and
     `expected_rate`).
   Say plainly that the promise counts only sessions that did the same thing (ran the same command), and that a
   verdict needs at least 3 such sessions and a drop too big to be luck. For a check, add that the checkup also counts
   how often it fired and how often the agent sent the call again and it worked (a stop that wasn't needed).
4. Ask yes or no for each fix (the user may send an edited one instead). Never write without a yes.
   When there are 2 or more repeated mistakes, also offer to leave ONE of them unfixed for 7 days as a comparison:
   "Many mistakes stop by themselves. If this one drops as much as the fixed ones, the fixes get no credit."
   Only with the user's yes, run
   `python3 "${CLAUDE_PLUGIN_ROOT}/scripts/fix.py" --data "${CLAUDE_PLUGIN_DATA}" hold --history --json --signature "<signature>"`.
5. For each yes run, for a check:
   `python3 "${CLAUDE_PLUGIN_ROOT}/scripts/fix.py" --data "${CLAUDE_PLUGIN_DATA}" apply --history --json --kind check --signature "<signature>" --pattern "<regex>" --hint "<approved hint>"`
   or for a rule:
   `python3 "${CLAUDE_PLUGIN_ROOT}/scripts/fix.py" --data "${CLAUDE_PLUGIN_DATA}" apply --history --json --signature "<signature>" --rule "<approved rule>"`
   (add `--expected <rate>` only if the user asked for a different promise). Quote arguments safely.
6. Show what changed: for a check, that it is on (nothing was added to AGENTS.md or CLAUDE.md); for a rule, the block
   added to AGENTS.md and whether the `@AGENTS.md` line was added to CLAUDE.md. Then the saved prediction (title,
   before rate, promised rate, deadline). If `prediction` is null, say why from `note`.
7. Tell them: `/agent-checkup:checkup` checks the promise later, and a fix that misses can be removed with
   `/agent-checkup:fix remove <fix-id>`.
