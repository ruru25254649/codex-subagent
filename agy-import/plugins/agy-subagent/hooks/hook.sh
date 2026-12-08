#!/bin/sh
# agy-subagent hook shim for Claude Code and Codex: `hook.sh <host> <event>`. Costs one directory
# test unless this machine has subagent jobs; silent when the CLI is missing.
state="${AGY_SUBAGENT_STATE:-${XDG_STATE_HOME:-$HOME/.local/state}/agy-subagent}"
bin="${AGY_SUBAGENT_BIN:-agy-subagent}"
if [ -d "$state/jobs" ] && command -v "$bin" >/dev/null 2>&1; then
  exec "$bin" hook "${1:-}" "${2:-}"
fi
cat >/dev/null 2>&1
exit 0
