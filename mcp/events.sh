#!/bin/sh
# Launcher for mcp/events.py (stdio MCP Events server & external event producers).
# Prefers the plugin's venv Python (when built) for sub-millisecond in-process replay,
# and falls back to python3 (>= 3.10) on PATH.
set -eu
ROOT="${CLAUDE_PLUGIN_ROOT:-$(CDPATH= cd -- "$(dirname -- "$0")/.." && pwd)}"
PY=""
if [ -n "${FACTORY_PYTHON:-}" ] && [ -x "$FACTORY_PYTHON" ]; then
  PY="$FACTORY_PYTHON"
elif [ -n "${CLAUDE_PLUGIN_DATA:-}" ] && [ -x "$CLAUDE_PLUGIN_DATA/venv/bin/python" ]; then
  PY="$CLAUDE_PLUGIN_DATA/venv/bin/python"
elif [ -n "${XDG_CACHE_HOME:-}" ] && [ -x "$XDG_CACHE_HOME/factory-guard/venv/bin/python" ]; then
  PY="$XDG_CACHE_HOME/factory-guard/venv/bin/python"
elif [ -n "${HOME:-}" ] && [ -x "$HOME/.cache/factory-guard/venv/bin/python" ]; then
  PY="$HOME/.cache/factory-guard/venv/bin/python"
else
  PY="python3"
fi
if ! "$PY" -c 'import sys; sys.exit(0 if sys.version_info >= (3, 10) else 1)' 2>/dev/null; then
  printf 'factory-events: Python 3.10+ required (found %s)\n' "$PY" >&2
  exit 2
fi
exec "$PY" "$ROOT/mcp/events.py" "$@"
