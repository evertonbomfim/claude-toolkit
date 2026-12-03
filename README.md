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
