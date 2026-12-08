#!/bin/sh
# codex-subagent hook shim for Claude Code. Costs one directory test unless this
# machine has subagent jobs; silent when the CLI is missing.
state="${CODEX_SUBAGENT_STATE:-${XDG_STATE_HOME:-$HOME/.local/state}/codex-subagent}"
bin="${CODEX_SUBAGENT_BIN:-codex-subagent}"
if [ -d "$state/jobs" ] && command -v "$bin" >/dev/null 2>&1; then
  exec "$bin" hook claude "${1:-}"
fi
cat >/dev/null 2>&1
exit 0
