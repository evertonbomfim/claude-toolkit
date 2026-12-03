---
name: preflight
description: Token-efficiency model preflight. Use when a prompt carries "[token-efficiency advisory]" or "[token-efficiency]" context, when the user asks about the preflight block, its status, stats or calibration, or wants to check a prompt, learn/forget a tier rule, replay past sessions, or turn the check on or off.
argument-hint: "[status | stats | savings | check --prompt \"...\" --model opus | pending | replay | off | on | -h]"
allowed-tools: Bash(python3 "${CLAUDE_SKILL_DIR}/scripts/preflight.py" *), Bash(python "${CLAUDE_SKILL_DIR}/scripts/preflight.py" *), Bash(py "${CLAUDE_SKILL_DIR}/scripts/preflight.py" *)
---

# Token-efficiency preflight

The plugin's `UserPromptSubmit` hook (zero API cost) rates the first prompt of each session
from tier 1 to 4 and compares it with the active model's tier. This skill covers the parts
the hook cannot do alone: the haiku scope check, the justification loop and the commands.

CLI: `python3 "${CLAUDE_SKILL_DIR}/scripts/preflight.py" <command>`. On Windows use `python`
(or `py` if `python` is missing) instead of `python3`. Hook messages give the exact command
for this machine; prefer it when present.

## Invoked by the user with arguments

Arguments: `$ARGUMENTS`

If there are arguments, run the CLI with them, show the output, and briefly explain anything
that needs action. With no arguments and no hook context, run `status`.

## Tiers

| Tier | Task | Model |
| --- | --- | --- |
| 1 | factual question, listing, formatting, typo, rename | `haiku` |
| 2 | localized edit, unit test, small script, short docs | `sonnet` (default/low effort) |
| 3 | multi-file refactor, investigative debugging, integration, planning | `sonnet` (medium/high effort or thinking) |
| 4 | architecture, migration, root-cause analysis, incident, system design | `opus` (high effort/thinking) |

Model tier = family tier adjusted by effort/thinking (`policy.json` → `model_tiers`).

## Flow A: advisory (`[token-efficiency advisory]` in context)

The hook let the prompt through, but the model looks two or more tiers above the task.

1. Before any work, delegate the scope check to a subagent with `model: "haiku"`. Never spend
   Opus or Sonnet reasoning on classifying complexity yourself. Pass the user's request and the
   tier table above; ask for one tier number plus a one-line reason.
2. Subagent tier ≤ the estimated tier: tell the user in one line and suggest `/model <recommended>`.
   Wait until they switch or tell you to proceed.
3. Subagent tier > the estimated tier: proceed silently.
4. Close it in every case: `preflight.py resolve --tier <N> --reason "<short reason>"`.

## Flow B: insisted (`[token-efficiency]` in context, re-sent blocked prompt)

The user re-sent a blocked prompt and kept the premium model. Before doing the task, ask once,
as a numbered list in plain text (AskUserQuestion allows only four options):

1. Hidden complexity
2. Maximum quality needed
3. A cheaper model failed before
4. Intentional model comparison
5. Accidental default

Record the answer:
- Recurring domain pattern (e.g. "terraform state" is always deep work):
  `preflight.py learn --terms "terraform,state" --min-tier 4 --reason "<why>"`. All terms must
  match (word boundaries, `*` suffix = prefix wildcard). This also closes the pending item.
- Anything else: `preflight.py resolve --reason "<choice>"`.
- Answer 5: suggest `/model <recommended>` and wait. Otherwise do the task right away.

## Flow C: fallback

If you suspect the hook context was lost (e.g. after compaction) or the user asks whether
anything is pending, run `preflight.py pending` and follow what it prints.

## Commands

- `status`: enabled state, last verdict, pending justifications, learned patterns (with indexes)
- `stats [--days 30]`: decisions, models, tier pairs, compliance rate = complied / (complied + insisted)
- `check --prompt "..." --model opus [--effort high] [--thinking] [--json]`: dry run
- `pending`: anything waiting for a justification or a haiku check
- `resolve`, `learn`, `forget --index N`: the justification and learning loop
- `replay [N]`: read-only, how the current policy would have rated your last N sessions
- `savings [--days 30] [--json]`: estimated cost avoided: flagged sessions' real token usage priced on the
  model they moved to vs the model they were flagged on (prices: `pricing` in `policy.json`)
- `backtest [samples.jsonl] --candidate new-policy.json`: compare policy changes; `test`: smoke tests
- `on` / `off`: kill switch (`~/.claude/token-efficiency/OFF`; `TOKEN_EFFICIENCY_OFF=1` also disables)

## Calibration rules

- Blocks need positive trivial evidence: `model_tier - task_tier >= 2`, confidence ≥ 2 and at
  least 2 trivial keyword hits. Absence of complexity keywords never blocks.
- Advisories need keyword evidence (`thresholds.advisory_min_confidence: 1`). Set it to 0 to also
  run Flow A on prompts with no keywords at all (noisier, catches more).
- If `stats` shows insistences exceeding switches, the block is too eager. Look at the
  justification reasons, add `learn` rules, or raise `block_min_trivial_hits`/`block_min_confidence`.
- To tune without editing the plugin (updates would overwrite it), copy `policy.json` elsewhere
  and set `TOKEN_EFFICIENCY_POLICY` to it. Test changes with `backtest` and `replay` first.
- Underpowered blocks (heavy task on a light model) ship disabled: `underpowered.enabled`.

## Escape hatches

- Resend the exact same prompt: always passes (recorded as `complied` or `insisted`).
- Add `!keep` or `--keep-model` anywhere in the prompt.
- `preflight.py off`, or `TOKEN_EFFICIENCY_OFF=1`, or disable the plugin with `/plugin`.
- Any internal error, missing policy or unknown model: the hook allows the prompt.
