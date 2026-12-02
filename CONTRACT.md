# Agent Checkup v0.3: how the pieces fit (builders read this first)

Plan: ~/agents/ceo/reports/2026-11-26-plugin-build-plan.md (§2, §4–§7). Product line: "AI agent monitoring that fixes what it finds".

## Hard rules
- **No network.** Never import socket, urllib, http, requests or ssl, and never run a subprocess that reaches the network.
  Transcripts are private. A test enforces this.
- **Standard library only, Python 3.9+.** macOS ships 3.9 as /usr/bin/python3, so use `from __future__ import annotations`
  and no `match`. Run tests with `/usr/bin/python3 -m unittest discover -s tests`.
- **Data goes only in `core.data_dir()`**, plus the project's own AGENTS.md and CLAUDE.md (written by `/fix`, with the user's yes).
  Tests set `AGENT_CHECKUP_DATA` to a temp dir and never touch real `~/.claude`.
- **Everything stored is redacted** with `core.redact()`. Fake secrets in tests are built from pieces
  (`"sk" + "-" + "abc…"`), so no secret-shaped literal appears in a file.
- Each script runs from anywhere: `sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))`, then `import core`.
- Plain words in everything the user sees: short sentences, real counts, no jargon.

## Files and owners
| File | Owner | What |
|---|---|---|
| scripts/core.py, scripts/capture.py, hooks/hooks.json | done (step 1) | data dir, redact, facts, labels (`signature`), `find_patterns`, `per100`, `sessions_in`, `real_failures` |
| scripts/history.py | checkup builder | reads past Claude Code transcripts into failure facts |
| scripts/checkup.py, skills/checkup/SKILL.md | checkup builder | the report |
| scripts/agents_md.py, scripts/fix.py, skills/fix/SKILL.md | fix builder | AGENTS.md writer, propose/apply/remove fixes |
| scripts/predict.py | prediction builder | save and check predictions |
| scripts/checks.py, scripts/guard.py | v0.3 | checks: test a pattern on the past, the PreToolUse hook that stops a known bad call once |
| README.md, LICENSE, tests/test_cycle.py, tests/test_no_network.py | tests/README builder | full cycle, no network, docs |

## Facts (core.py)
One JSON object per line in `data_dir()/facts/YYYY-MM-DD.jsonl`, written by the hook. A failure fact comes from `core.failure_fact(...)`:
`{ts, event:"PostToolUseFailure", source:"hook"|"history", session, cwd, project, tool, tool_use_id, command, error, exit_code, interrupt}`.
Other events are `PostCompact` and `SessionEnd`: `{ts, event, session, cwd, project, …}`.
`project` = `core.project_of(cwd)`, the nearest folder above cwd that holds `.git`.

## history.py
- `scan(projects_root: Path = ~/.claude/projects, since: datetime | None = None) -> tuple[list[dict], set[str]]`
  - Reads every `*.jsonl` transcript.
  - A failed tool call is a `user` line whose `message.content` list holds `{"type":"tool_result","is_error":true,"tool_use_id","content"}`.
    `content` is either a string or a list of `{"type":"text","text"}`.
  - Finds the matching `tool_use` (by id, in an earlier `assistant` line) for `name` and `input`.
  - Each line has `cwd`, `sessionId` and `timestamp`.
  - Builds each fact with `core.failure_fact(..., source="history", tool_use_id=id)`.
  - Returns `(facts, session_ids)`, so a project's session count includes sessions with no failures.
  - Skips unreadable lines. Skips "user rejected" results: Claude Code writes those as tool_result errors too, and
    `core.noise_reason` already filters them.
- `load(project: str | None = None, since: datetime | None = None) -> tuple[list[dict], int]`
  - Returns cached history facts plus the session count for that project.
  - The cache is `data_dir()/history.json`: `{scanned_at, facts, sessions: {project: [ids]}}`, rebuilt by `scan`.

## predict.py
- Storage: `data_dir()/predictions.json`, holding `{"predictions": [ … ]}`.
- Each record: `{id, project, fix_id, title, signatures: [..], rule, created, deadline, before_rate, before_count,
  before_sessions, expected_rate, status: "pending"|"hit"|"missed"|"removed", checked, after_rate, after_count, after_sessions}`.
- Rates are failures carrying any of `signatures` per 100 sessions (`core.per100`).
- `save(project, fix_id, title, signatures, rule, before_count, before_sessions, expected_rate, days=7) -> dict`
- `check(project: str | None = None, now: datetime | None = None, min_sessions: int = 3) -> list[dict]`
  - Measures with live hook facts only (`core.load_facts(since=created, project=…)`); sessions = `core.sessions_in` of those facts.
  - `hit`: deadline passed or at least min_sessions sessions, and after_rate <= expected_rate.
  - `missed`: deadline passed and after_rate > expected_rate.
  - Otherwise `pending`, with the numbers so far.
  - Writes the updated statuses back and returns every record for the project, newest first.
- `mark_removed(fix_id) -> dict | None`.

## agents_md.py / fix.py
- Each fix is one block in the project's AGENTS.md, between markers:
  `<!-- agent-checkup:fix <fix_id> -->` … `<!-- /agent-checkup:fix <fix_id> -->`.
  Inside the markers: a short rule, plus a comment line with the signature and the promised number.
  - The user's own lines are never changed or deleted. Remove takes out only the marked block.
- CLAUDE.md gets one line, `@AGENTS.md`, added once and only if it is missing.
  - Creates CLAUDE.md if absent. Records whether it added the line, so a full undo can take out only that line.
- `fix.py propose [--project P] [--history] --json`
  - Lists the project's patterns (`core.find_patterns`) that have no active fix.
  - Fields: id, signature, count, sessions, examples, and `before_count` / `before_sessions` / `before_rate`.
  - Includes a suggested `expected_rate` (default: 20% of before_rate, rounded to 2 decimals).
- `fix.py apply --project P --signature S --rule "TEXT" [--expected R] [--days 7] [--title T]`
  - Writes the block, then calls `predict.save`, then prints JSON with the fix_id, the AGENTS.md path and the prediction.
  - The rule text comes from the user's Claude session (the skill drafts it, the user approves it). The plugin calls no model.
- `fix.py remove FIX_ID [--project P]` takes out the block and marks the prediction removed.
- `fix.py undo-all [--project P]` removes every agent-checkup block, plus the `@AGENTS.md` line if the plugin added it.
- fix_id = `fx-` + the first 8 hex characters of sha256(project + signature).

## checks.py / guard.py (v0.3: checks before rules)
- A fix is a **check** when the mistake shows in the call itself, else a **rule** (AGENTS.md). Rules are read on every
  turn, so `fix.RULE_CAP` = 12 per project; checks are not capped (they cost nothing until they fire).
- Storage: `data_dir()/checks.json` = `{"checks": [{fix_id, project, tool, pattern, hint, signature, created}]}`.
  The fix_id is the same as a rule's would be, so one mistake has at most one fix of either kind.
- `guard.py` is the PreToolUse hook (timeout 5 s). For a call whose project and tool match a check and whose input
  (`core.input_command`, first 4000 chars) matches the pattern: the first time in a session it denies with
  `[agent-checkup check <fix_id>] <hint> …`; the same call (same session, check and input, within 24 h) sent again is
  allowed. Both write a `CheckFired` fact `{ts, event, fix_id, session, cwd, project, tool, tool_use_id, command,
  repeat, signature}`. Any error inside the hook lets the call run. State: `data_dir()/check_state.json`.
- A transcript result carrying the mark is noise `core.CAUGHT_BY_CHECK`, never a real failure.
- `checks.evaluate` / `fix.py test-check --signature S --pattern P [--history]`: share of this signature's recorded
  failures the pattern catches (needs >= 90%), and past calls of the same tool (`history.uses_of`) it would have
  stopped although they worked (wrong stops <= 10% of its stops). A call whose output shows the signature's error line
  counts as failed even if the tool reported success (zsh). `apply --kind check` refuses a pattern that fails this.
- `fix.py apply --kind check --signature S --pattern P --hint H` adds the check and saves a prediction with
  `kind: "check"`. Nothing is written to AGENTS.md or CLAUDE.md. `remove` and `undo-all` handle checks too.
- Grading (predict.py): as for rules (chance sessions, Fisher test, comparison mistakes), where a fire also counts as a
  chance. Extra fields: `stops`, `repeats`, `wrong_stops` (repeats that ran and did not fail). Wrong stops above
  20% of stops make a hit `unclear`. `retire` when a check never fired in 30+ chance sessions.

## checkup.py
`checkup.py [--history] [--all] [--json] [--project P]`. The default project is `core.project_of(os.getcwd())`.
The report has these parts:
1. "In the last 7 days: N failures in M sessions (X per 100 sessions)".
2. Top 3 causes: label, count, sessions, one example.
3. "Mistakes your agents repeat": the patterns.
4. Predictions: hit, missed or pending, with the numbers. For a missed one, the line to remove it: `/agent-checkup:fix remove <id>`.
5. Fix receipt: for each hit, a short text card, e.g. "fix X: predicted −80%, measured −85%", plus an install line placeholder.

`--history` adds past transcripts (history.py) so it works on day 1.

## agents.py (checkup.py --agents)
- One entry per agent. An agent = the nearest folder above a session's cwd holding CLAUDE.md, AGENTS.md or .claude/,
  looking no higher than `core.project_of(cwd)`; else the project. Temp folders are left out.
- Per agent: this week vs last week (failures, sessions, per 100), trend better/same/worse/new/idle/few, new mistakes
  (seen this week in 2+ sessions, never in the 3 weeks before), best fix (biggest repeated mistake without a rule), and
  rule grades from `predict.check`. Last week under 3 sessions: compared with the 3 weeks before instead.
- Wiki folders (`*-wiki`) and dated run folders (`2026-11-29-…`) belong to the agent above them.
- Teams: an agent's nearest parent folder with its own marker that is a hivey team (`.swarm/`) or sits inside the
  repo (not the repo root). Shown when 2+ agents (the team folder itself counts as "lead") had sessions; team totals
  and trend, members listed under it, in `teams`.
- Folders with fewer than 3 sessions in 2 weeks and no alert are only counted in `small`.
- `history.json` session_info carries each session's `cwd`, so past sessions split by agent too.
