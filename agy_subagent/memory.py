"""Workspace memory for an agy subagent: the shared choice of memory, delivered the way `magy`
delivers it.

`mem prepare --client agy` gives the session environment, and agy's `PreInvocation` hook from
memory-framework's `mem-v4` plugin injects the profile in full on the first model call, a compact
delta after an external `mem publish`, and again after a compaction. Nothing is written into a
system prompt.
"""
from __future__ import annotations

import os
import subprocess

from subagent_core.memory import RESERVED, Memory, MemorySetupError, transcript_has_profile

PLUGIN_NAME = "mem-v4"


class AgyMemory(Memory):
    CLIENT = "agy"
    MEM_ENV = "AGY_SUBAGENT_MEM_BIN"


def plugin_problem(agy_bin: str) -> str | None:
    """Why agy would not inject memory, or None: the `mem-v4` plugin must be installed and enabled."""
    if os.environ.get("AGY_SUBAGENT_MEM_PLUGIN_CHECK") == "0":
        return None
    try:
        done = subprocess.run([agy_bin, "plugin", "list"], capture_output=True, text=True, timeout=60)
    except (OSError, subprocess.TimeoutExpired) as exc:
        return f"cannot list agy plugins: {exc}"
    # Lines look like `- mem-v4 (enabled, 4.0.0)`.
    for line in done.stdout.splitlines():
        text = line.strip()
        if text.startswith(f"- {PLUGIN_NAME} ("):
            flags = [word.strip() for word in text.split("(", 1)[1].rstrip(")").split(",")]
            if "enabled" in flags:
                return None
            return f"agy's `{PLUGIN_NAME}` plugin is disabled (`agy plugin enable {PLUGIN_NAME}`)"
    return (
        f"agy has no `{PLUGIN_NAME}` plugin, so it would not inject memory. Install it once with "
        f"`agy plugin install <memory-framework>/plugins/agy-mem`"
    )

MEMORY = AgyMemory()
mem_executable = MEMORY.mem_executable
profiles = MEMORY.profiles
choices_text = MEMORY.choices_text
resolve = MEMORY.resolve
prepare = MEMORY.prepare
child_environment = MEMORY.child_environment

__all__ = [
    "MEMORY", "RESERVED", "MemorySetupError", "child_environment", "choices_text", "mem_executable", "prepare",
    "profiles", "resolve", "transcript_has_profile", "PLUGIN_NAME", "plugin_problem",
]
