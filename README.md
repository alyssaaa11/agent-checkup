# Agent Checkup

**Every fix you give your AI agents gets a grade.**

You add a rule to CLAUDE.md and hope. Agent Checkup turns each fix into a bet: before it goes live it writes down how
much the mistake should drop, then checks your real sessions and marks it **worked** or **didn't work**. It counts
only sessions where the agent had a chance to make that mistake, and calls a fix "worked" only when the drop is too
big to be luck. Fixes that didn't work get removed instead of piling up.

A Claude Code plugin, fully local: it notices the mistakes your agent keeps repeating and, only when you say yes,
fixes each one with a **check** when it can and a **rule** when it can't, then grades it.

**Checks first, rules only when needed.** Every rule in `AGENTS.md` is read on every turn, so rules cost context and
can nudge the agent in places they weren't meant for. When a mistake can be spotted in the call itself (the command,
file path or URL), a check is better: a small hook stops that one call and tells the agent what to do instead. It
costs nothing the rest of the time. Before a check is offered, it is tested on your past sessions: it must catch at
least 90% of the recorded mistakes, and at most 1 in 10 of the calls it would have stopped may be calls that worked.
A check stops a call only once; if the agent sends the same call again unchanged, it runs, so a wrong match costs
one retry. Rules are for mistakes a pattern can't spot, and a project keeps at most 12 of them.

## What it does

1. **Watch.** Small hooks save each failed tool call, compaction and session end on your machine. Secrets are
   redacted before anything is written. One more hook runs before each tool call and does nothing unless you have
   turned on a check that matches it.
2. **`/agent-checkup:checkup`** shows the last 7 days: how many failures, the top 3 causes, and the mistakes your
   agents repeat. Add `--history` to scan your past Claude Code sessions, so the first report is useful on day 1.
3. **`/agent-checkup:fix`** proposes one fix per repeated mistake: a check with its test numbers ("catches 9 of 9
   recorded mistakes, would have stopped 0 of 1,200 past calls that worked"), or a rule when no check fits. If you
   say yes, it turns the check on (nothing is added to `AGENTS.md`) or writes the rule into the project's
   `AGENTS.md`, and saves a prediction, for example "this error: 17 per 100 sessions down to 3 in 7 days".
4. **`/agent-checkup:agents`** gives one line per agent: this week vs last week (better, same or **worse**), new
   mistakes that never showed up before, the one fix that would cut the most of that agent's mistakes, and how its
   fixes were graded. An agent is a folder with its own `CLAUDE.md` or `AGENTS.md`, so several agents kept in one
   repo each get their own line. Teams (a folder whose agents sit inside it, like a hivey swarm) get team totals and
   a line per member. Agents and teams that got worse or picked up a new mistake are marked `!!` and listed first.
5. **Prediction check.** The next `/agent-checkup:checkup` says **hit**, **missed** or **pending** for each
   prediction, with the numbers. For a fix that missed, it shows the one line that removes it. For a check it also
   shows how often it fired and how often the agent sent the call again and it worked (a stop that wasn't needed);
   too many of those make the grade **unclear**, and a check that never fires in 30 sessions is offered for removal.

The plugin calls no model. Pattern finding is plain scripts.

## Install

Try it locally:

```
claude --plugin-dir ./agent-checkup
```

From GitHub:

```
/plugin marketplace add alyssaaa11/agent-checkup
/plugin install agent-checkup@agent-checkup
```

Needs `python3` (the macOS one is fine). Standard library only, nothing to install.

## What it stores and where

- Facts: `~/.claude/plugins/data/agent-checkup*/facts/YYYY-MM-DD.jsonl`, one line per event.
- `history.json` (the cache of your past transcripts), `predictions.json` and `checks.json` (your checks), in the
  same data folder.
- In your project, only when you say yes to a fix: a marked block in `AGENTS.md`, and one `@AGENTS.md` line in
  `CLAUDE.md` if it was missing. Your own lines are never changed.
- Secrets (keys, tokens, passwords) are redacted before saving.
- Compaction summaries are not stored, because they can hold private work. Only the fact that a compaction happened.

## No network

Agent Checkup makes no network calls. It reads your transcripts locally and nothing leaves your machine. The test
suite checks this: no networking imports, and every script is run with sockets blocked.

## Uninstall

1. Run `/agent-checkup:fix undo-all` in each project to turn its checks off and take the rules out of `AGENTS.md`
   (and the `@AGENTS.md` line, if the plugin added it).
2. Remove the plugin.
3. Delete the data folder, `~/.claude/plugins/data/agent-checkup*`.

## Tests

```
/usr/bin/python3 -m unittest discover -s tests
```

## Status

Version 0.3 is an early release. Finding repeated mistakes and adding checks and rules works today. Checking whether a fix
kept its promise needs about a week of your own sessions after the fix, so the first grades show up after that.
We are still measuring how often its fixes hit on real projects, and will publish those numbers when we have them.
Bug reports and ideas are welcome in GitHub issues.

## Team plan (early access)

Planned for teams: **$19 per developer per month**. It adds:

- shared rules across the team, so a fix that worked for one developer's agent is offered to everyone's;
- a weekly report of which fixes worked, across all the team's projects.

It isn't built yet and no payment is taken. If your team would use it,
[ask for early access](https://github.com/alyssaaa11/agent-checkup/issues/new?template=team-plan.yml): team size and
which agents you use, nothing else. The plugin itself stays free and local.

## License

MIT. See `LICENSE`.
