# token-efficiency

Stops you from spending an expensive model on a trivial task, without getting in the way of
real work. It runs locally: no API calls, no tokens, about 35 ms per message.

```
/plugin install token-efficiency --marketplace evertonbomfim/claude-toolkit
```

Needs Python 3.9+. On Windows, also [Git for Windows](https://git-scm.com/downloads/win)
(Claude Code runs hooks through Git Bash). Start a new session after installing.

## How it works

It only looks at **your first message in each session**:

1. It rates the task from 1 to 4 (keywords in English and Portuguese, file paths, code blocks,
   step lists, length).
2. It rates the model you're on the same way (family + effort/thinking).
3. It compares them:

| Situation | What happens |
| --- | --- |
| The model fits the task | Nothing. This is the usual case. |
| The model is 2+ levels above the task **and** the message has 2+ clear trivial keywords | **Blocked**, with the suggested `/model`. |
| The model is 2+ levels above the task, with weaker keyword evidence | Goes through. Claude first asks a cheap Haiku helper to rate the task, and suggests switching only if Haiku agrees it's small. |

| Tier | Task | Suggested model |
| --- | --- | --- |
| 1 | factual question, listing, formatting, typo, rename | `haiku` |
| 2 | localized edit, unit test, small script, short docs | `sonnet` |
| 3 | multi-file refactor, investigative debugging, integration, planning | `sonnet` with more effort |
| 4 | architecture, migration, root-cause analysis, incident, system design | `opus` |

### When you're blocked

- **Switch**: run the suggested `/model`, then resend the same message.
- **Insist**: resend the exact same message. It always goes through. Claude asks once why you
  kept the bigger model and records the answer, so recurring cases stop being flagged.
- **Skip**: add `!keep` anywhere in the message.

## Commands

Inside Claude Code: `/token-efficiency:preflight <command>`

| Command | What it does |
| --- | --- |
| `status` | on or off, last decision, anything pending, learned rules |
| `stats [--days 30]` | decisions, models, and how often you switched vs. insisted |
| `savings [--days 30]` | estimated money saved: the same tokens priced on the cheaper model vs. the one you were on |
| `check --prompt "..." --model opus` | how a message would be rated (dry run) |
| `replay [N]` | how your last N real sessions would have been rated (read-only) |
| `off` / `on` | turn it off or back on |
| `learn`, `forget`, `resolve`, `pending` | the learning loop (Claude normally runs these) |
| `backtest`, `test` | try policy changes on sample prompts; run the test suite |

Want it as a terminal command too? Add this to `~/.zshrc` or `~/.bashrc`:

```bash
preflight() {
  local cli
  cli=$(ls -d ~/.claude/plugins/cache/claude-toolkit/token-efficiency/*/skills/preflight/scripts/preflight.py 2>/dev/null | sort -V | tail -1)
  python3 "$cli" "$@"
}
```

## Savings estimate

`savings` reads your local session logs. For each session the preflight flagged, it prices every reply's real
token usage twice: on the model that produced it and on the model you were on when flagged. Replies on a
cheaper model count the difference. It assumes the bigger model would have used the same tokens, counts the
main conversation only, and uses API list prices from `pricing` in `policy.json` (dated). On a Pro/Max plan
read it as usage moved off the bigger model, not money.

## Privacy

Your messages are never written to disk. Only a short fingerprint (truncated SHA-256), word
count, model, ratings and matched rule keywords are kept, in `~/.claude/token-efficiency/`
(`state.json`, `events.jsonl`, `learned.json`, `last-verdict.json`). `replay` reads your
session logs but prints to the terminal only. Nothing leaves your machine.

## Reliability

It never stops a message because something went wrong: broken input, missing or corrupted
files, an unknown model or any internal error all let the message through. State is bounded
(200 sessions, 20 pending items) and written atomically.

## Tuning

The rules live in `skills/preflight/policy.json` (thresholds, keywords, model tiers). Plugin
updates overwrite that file, so to customize, copy it somewhere and point the hook at your copy
in `~/.claude/settings.json`:

```json
{ "env": { "TOKEN_EFFICIENCY_POLICY": "/Users/you/.claude/token-efficiency/policy.json" } }
```

Check a change before relying on it: `/token-efficiency:preflight replay` on your own sessions,
or `backtest --candidate your-policy.json`. Useful knobs:

- `thresholds.advisory_min_confidence`: `1` (default) runs the Haiku check only when there's a
  keyword signal; `0` also runs it on messages with no keywords (noisier).
- `thresholds.block_min_trivial_hits` / `block_min_confidence`: raise them if you insist more
  often than you switch (`stats` shows this).
- `underpowered.enabled`: also block heavy tasks on light models (off by default).

Other environment variables: `TOKEN_EFFICIENCY_HOME` (data folder), `TOKEN_EFFICIENCY_OFF=1`.

## Model detection

Claude Code doesn't send the active model with each message, so the hook checks, in order:
the session log (latest model reply or `/model` switch), the model announced at session start,
`ANTHROPIC_MODEL`, and the `model` in your settings files. If none works, it lets the message
through. Effort comes from the hook input, `CLAUDE_CODE_EFFORT_LEVEL`, `CLAUDE_EFFORT` or
`effortLevel` in settings; thinking from `MAX_THINKING_TOKENS` or `alwaysThinkingEnabled`.

## Don't install it twice

If you ever added this hook by hand to a `settings.json`, remove that entry. Two copies would
read each other's block as a resend and let blocked messages through.
