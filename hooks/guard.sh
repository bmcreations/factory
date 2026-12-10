#!/bin/sh
# Starts hooks/guard.py only when the project has a factory.yml under one of the three names
# bin/factory looks for (CONFIG_NAMES) and python3 is on PATH. Otherwise it exits 0 without
# starting a process, so a project with no factory.yml pays only this file test.
d="${CLAUDE_PROJECT_DIR:-$PWD}"
if [ -f "$d/factory.yml" ] || [ -f "$d/docs/factory.yml" ] || [ -f "$d/factory/factory.yml" ]; then
  command -v python3 >/dev/null 2>&1 || exit 0
  # No exec: whatever python3 exits with, the hook exits 0, so it can never block a call (exit 2).
  python3 "${CLAUDE_PLUGIN_ROOT:-${0%/*}/..}/hooks/guard.py" "$@"
fi
exit 0
