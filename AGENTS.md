# claude-toolkit

A Claude Code plugin marketplace: `.claude-plugin/marketplace.json` lists the plugins, one folder each under `plugins/`.

## Done means

A change is done when all of these hold:

- `bash plugins/token-efficiency/skills/preflight/scripts/smoke-test.sh` ends with `0 failed`.
- `claude plugin validate .` and `claude plugin validate plugins/<name>` both pass.
- Any change inside `plugins/<name>/` bumps `version` in **both** `plugins/<name>/.claude-plugin/plugin.json` and that plugin's entry in `marketplace.json`, to the same value. Installed copies update only when the version changes.
- Commits land on `main` as forward pushes (`main` blocks force-pushes and deletion).

## token-efficiency invariants

Its hook runs on every prompt of every user who installs it, so these hold everywhere in `plugins/token-efficiency/`:

- **Fail open.** Every path exits 0 and allows the prompt on any error, missing file or unknown model. A block is emitted only after state is saved, so "resend the same prompt" always passes.
- **Prompt text stays in memory.** Persist `prompt_hash`, counts, tiers and matched policy terms only.
- **Portable stdlib Python 3.9+** on macOS, Linux and Windows (Git Bash). Hooks start through `hooks/run-hook.sh`; stdin is read as UTF-8 bytes; files are written with `write_json_atomic`.
- **One registration.** The plugin's `hooks/hooks.json` is the hook's only registration; a second copy would read the first copy's block as a resend.
- **Prices are dated.** When updating `pricing` in `policy.json`, copy the rates from its `source` page and set `as_of`.
- **Policy changes are measured.** Before committing a `policy.json` change, run `preflight.py backtest --candidate <file>` (samples must keep `false blocks 0`) and `preflight.py replay`.

## Adding a plugin

Create `plugins/<name>/` with `.claude-plugin/plugin.json` and a README whose install line is `/plugin install <name> --marketplace evertonbomfim/claude-toolkit`, add its entry to `marketplace.json`, list it in the root README's table, and add its tests to `.github/workflows/test.yml`.
