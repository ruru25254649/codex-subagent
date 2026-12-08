"""Host hooks that deliver agy subagents' pushes to their parent: the shared hooks, for this kind."""
from __future__ import annotations

from subagent_core.hostpush import HostPush

from . import api

PUSH = HostPush(api.API, cli="agy-subagent", start_tool="agy_start", environment_prefix="AGY_SUBAGENT")
main = PUSH.main
claude = PUSH.claude
codex = PUSH.codex
agy = PUSH.agy
_listen = PUSH._listen
