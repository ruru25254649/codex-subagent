"""Plain-text rendering of results: the shared texts, and Codex's model and home lists."""
from __future__ import annotations

from subagent_core.fmt import job_text, profiles_text, wait_text

__all__ = ["homes_text", "job_text", "models_text", "profiles_text", "wait_text"]


def models_text(value: dict) -> str:
    return "\n".join(
        f"{m['model']}{' (default)' if m['default'] else ''}: efforts {', '.join(str(e) for e in m['efforts'])}"
        for m in value["models"] if not m["hidden"]
    )


def homes_text(value: dict) -> str:
    lines = []
    for home in value["homes"]:
        flags = [flag for flag, on in (("default", home["is_default"]), ("logged in", home["logged_in"])) if on]
        lines.append(f"{home['name']}: {home['path']}" + (f" ({', '.join(flags)})" if flags else " (not logged in)"))
    return "\n".join(lines)
