#!/bin/sh
# Launch the preflight hook with a working Python 3.9+ on macOS, Linux and
# Windows (Git Bash). On Windows `python3` is often missing or the Microsoft
# Store stub, so probe python3 / python / py. No Python found: exit 0 silently
# so the prompt still goes through (the hook always fails open).
script="${0%/*}/../skills/preflight/scripts/model-preflight.py"
case "$(uname -s 2>/dev/null)" in
  MINGW*|MSYS*|CYGWIN*) ;;
  *) command -v python3 >/dev/null 2>&1 && exec python3 "$script" ;;
esac
for py in python3 python py; do
  if "$py" -c 'import sys; sys.exit(sys.version_info < (3, 9))' </dev/null >/dev/null 2>&1; then
    exec "$py" "$script"
  fi
done
exit 0
