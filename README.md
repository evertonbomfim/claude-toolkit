# claude-toolkit

My Claude Code plugins, installable as a plugin marketplace.

## Install

In Claude Code (2.1.275 or later), one command:

```
/plugin install token-efficiency --marketplace evertonbomfim/claude-toolkit
```

On older versions, add the marketplace first:

```
/plugin marketplace add evertonbomfim/claude-toolkit
/plugin install token-efficiency@claude-toolkit
```

Restart Claude Code (or start a new session) and it's active. Update later with
`/plugin marketplace update claude-toolkit`; disable or uninstall from `/plugin`.

## Installing with an agent

You can ask Claude Code to install it for you. Agents doing this for a user:

1. Confirm with the user first: the plugin runs a local hook on every message they send.
2. Run `claude plugin install token-efficiency --marketplace evertonbomfim/claude-toolkit`.
   On Claude Code older than 2.1.275, run `claude plugin marketplace add evertonbomfim/claude-toolkit`
   and then `claude plugin install token-efficiency@claude-toolkit`.
3. Check the [requirements](#requirements) (on Windows: Python and Git for Windows).
4. Tell the user to start a new Claude Code session. `/token-efficiency:preflight status` then
   shows `enabled: yes`.

## Plugins

| Plugin | What it does |
| --- | --- |
| [token-efficiency](plugins/token-efficiency/) | Local, zero-token preflight that stops trivial tasks from running on expensive models (e.g. a quick question on Opus) and suggests the right `/model`. |

## Requirements

Python 3.9+ and nothing else.

- macOS / Linux: `python3` on the PATH.
- Windows: Python from python.org or the Microsoft Store (`python` or `py`), plus
  [Git for Windows](https://git-scm.com/downloads/win), which Claude Code uses to run hooks.
  Without Git Bash the plugin stays inactive (your messages still go through).

## License

[MIT](LICENSE)
