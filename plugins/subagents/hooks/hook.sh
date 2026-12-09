#!/bin/sh
# Hook shim of the subagents plugin: `hook.sh <host> <event>`, for Claude Code and agy. Costs one
# or two directory tests unless this machine has subagent jobs; never blocks the agent when the
# commands are missing. Either command handles the subagents of both kinds.
host="${1:-}"
event="${2:-}"
s="${XDG_STATE_HOME:-$HOME/.local/state}"
if [ -d "${CODEX_SUBAGENT_STATE:-$s/codex-subagent}/jobs" ] || [ -d "${AGY_SUBAGENT_STATE:-$s/agy-subagent}/jobs" ]; then
  for bin in "${CODEX_SUBAGENT_BIN:-codex-subagent}" "${AGY_SUBAGENT_BIN:-agy-subagent}"; do
    if command -v "$bin" >/dev/null 2>&1; then
      exec "$bin" hook "$host" "$event"
    fi
  done
fi
cat >/dev/null 2>&1
if [ "$host" = "agy" ]; then
  if [ "$event" = "Stop" ]; then printf '{"decision":"stop"}\n'; else printf '{}\n'; fi
fi
exit 0
