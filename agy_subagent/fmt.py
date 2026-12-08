"""Plain-text rendering of results: the shared texts, and agy's model list."""
from __future__ import annotations

from subagent_core.fmt import job_text, profiles_text, wait_text

__all__ = ["job_text", "models_text", "profiles_text", "wait_text"]


def models_text(value: dict) -> str:
    lines = [f"{m['model']} ({m['name']}): " + (f"effort {', '.join(m['efforts'])}" if m["efforts"] else "no effort setting")
             for m in value["models"]]
    lines.append("Each model takes only the efforts listed for it; `gemini-4-neon-high` names model and effort at once.")
    return "\n".join(lines)
