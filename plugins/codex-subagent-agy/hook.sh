#!/bin/sh
# codex-subagent hook shim for Antigravity. Costs one directory test unless this
# machine has subagent jobs; never blocks the agent when the CLI is missing.
event="${1:-}"
state="${CODEX_SUBAGENT_STATE:-${XDG_STATE_HOME:-$HOME/.local/state}/codex-subagent}"
bin="${CODEX_SUBAGENT_BIN:-codex-subagent}"
if [ -d "$state/jobs" ] && command -v "$bin" >/dev/null 2>&1; then
  exec "$bin" hook agy "$event"
fi
cat >/dev/null 2>&1
if [ "$event" = "Stop" ]; then printf '{"decision":"stop"}\n'; else printf '{}\n'; fi
