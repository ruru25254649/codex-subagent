"""What every kind's worker shares: how a turn loop stops, and the environment a subagent gets.

The worker itself speaks its agent's own protocol (Codex app-server, agy ACP) and stays with
the kind.
"""
from __future__ import annotations

from .memory import Memory

# The parent's own session, sandbox and messaging variables; a subagent (or a subagent of its own,
# started from its shell) must not take them for its own. A subagent of either kind can start
# subagents of the other, so the variables of both are cleared.
PARENT_PREFIXES = ("CLAUDE_CODE_", "CLAUDECODE", "CODEX_THREAD", "CODEX_SESSION", "CODEX_SANDBOX", "ANTIGRAVITY_")
PARENT_VARIABLES = ("CODEX_SUBAGENT_PARENT", "CODEX_SUBAGENT_HOST", "AGY_SUBAGENT_PARENT", "AGY_SUBAGENT_HOST")


class Stop(Exception):
    """Leave the main loop with a final status."""

    def __init__(self, status: str, error: str | None = None):
        super().__init__(error or status)
        self.status = status
        self.error = error


def clip(text: str, limit: int) -> tuple[str, bool]:
    if len(text) <= limit:
        return text, False
    return text[:limit], True


def child_environment(base: dict[str, str]) -> dict[str, str]:
    """The caller's environment without its memory session or anything that names it as parent."""
    return {
        key: value for key, value in Memory.child_environment(base).items()
        if not key.startswith(PARENT_PREFIXES) and key not in PARENT_VARIABLES
    }
