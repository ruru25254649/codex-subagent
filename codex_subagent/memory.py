"""Workspace memory for a Codex subagent: the shared choice of memory, delivered the way `mcodex`
delivers it.

`mem prepare --client codex` gives the session environment, and memory-framework's Codex hooks
(`mem install-hooks codex`, gated on `MEM_CODEX_HOOKS=1`) inject the profile at the session's first
prompt, a compact delta after an external `mem publish`, and again after a compaction. Each memory
choice is also registered as a `spawn_agent` role (`mem-<profile>`, `mem-inherit`, `mem-none`) for
this thread only, so the subagent's own subagents get memory the same way. Nothing goes into
developer instructions.
"""
from __future__ import annotations

from pathlib import Path

from subagent_core.memory import RESERVED, Memory, MemorySetupError, transcript_has_profile

ROLE_PREFIX = "mem-"
# The memory-framework hooks a Codex home needs for memory (`mem install-hooks codex`).
HOOK_EVENTS = ("sessionStart", "userPromptSubmit", "preToolUse", "subagentStart", "postCompact")


class CodexMemory(Memory):
    CLIENT = "codex"
    MEM_ENV = "CODEX_SUBAGENT_MEM_BIN"
    LIST_ON_INHERIT = True  # the profiles become the thread's `spawn_agent` roles


def role_overrides(listing: list[dict]) -> dict[str, str]:
    """Thread config registering one `spawn_agent` role per memory choice, as mcodex does with `-c`."""
    choices = [("inherit", "the same memory profile as you"), ("none", "no workspace memory")]
    choices += [(p["id"], f"the `{p['id']}` memory profile ({p['title'] or p['id']})")
                for p in listing if p["id"] not in RESERVED]
    return {
        f"agents.{ROLE_PREFIX}{choice}.description": (
            f"General-purpose subagent (all your tools, your model) with {what}. For a general subagent pick the "
            "`mem-*` type whose memory fits the task; specialized types start without workspace memory. "
            'With fork_turns="all" it also sees your history and memory.'
        )
        for choice, what in choices
    }


def hooks_problem(hooks: list[dict], home: Path) -> str | None:
    """Why Codex would not inject memory in this home, or None: memory-framework's hooks must be trusted."""
    if hooks and not any("command" in hook for hook in hooks):
        return None  # This Codex does not show hook commands; the first turn's check still reports a miss.
    found: dict[str, dict] = {}
    for hook in hooks:
        command = str(hook.get("command") or "")
        if "MEM_CODEX_HOOKS" in command and "hook codex" in command:
            found.setdefault(str(hook.get("eventName")), hook)
    missing = [event for event in HOOK_EVENTS if event not in found]
    untrusted = [event for event, hook in found.items()
                 if hook.get("trustStatus") != "trusted" or hook.get("enabled") is False]
    if not missing and not untrusted:
        return None
    what = f"missing ({', '.join(missing)})" if missing else f"not trusted or disabled ({', '.join(untrusted)})"
    return (
        f"memory-framework's Codex hooks are {what} in {home}, so Codex would not inject memory. "
        f"Install and trust them once: `CODEX_HOME={home} mem install-hooks codex` (or start mcodex there once)."
    )

MEMORY = CodexMemory()
mem_executable = MEMORY.mem_executable
profiles = MEMORY.profiles
choices_text = MEMORY.choices_text
resolve = MEMORY.resolve
prepare = MEMORY.prepare
child_environment = MEMORY.child_environment

__all__ = [
    "MEMORY", "RESERVED", "MemorySetupError", "child_environment", "choices_text", "mem_executable", "prepare",
    "profiles", "resolve", "transcript_has_profile", "HOOK_EVENTS", "ROLE_PREFIX", "hooks_problem", "role_overrides",
]
