"""The subagent's side of reporting: its `notify_parent` tool and what it is told about it, for every kind.

What a subagent sends falls in two classes. A `question` (it is blocked until the parent decides) and
a `finding` (something the parent must act on now) are *pushed*: they are delivered to the parent
and wake it. A `progress` note is only recorded: it shows in the job's status and journal for the
parent or a monitor to look at, and reaches the parent with the next update that wakes it anyway;
it never interrupts the parent. The final answer of each turn is pushed by the worker itself.

Each note costs the subagent a step over its whole context. Nothing is refused, but a progress
note sent within PROGRESS_EVERY seconds of the last is answered with a reminder to send fewer.
"""
from __future__ import annotations

from datetime import datetime

from .store import Job, StoreError

LIMIT = 4000
KINDS = ("question", "finding", "progress")
PUSHED_KINDS = ("question", "finding")
PROGRESS_EVERY = 600.0   # seconds; progress notes closer together than this draw a reminder

DESCRIPTION = (
    "Tell the parent agent that delegated this task something before your turn ends, without ending it. "
    "Your final answer reaches the parent by itself when the turn ends, so most turns need no other message. "
    "kind `question`: you are blocked until the parent decides (wakes the parent). kind `finding`: something "
    "the parent must act on now, such as a serious problem or a result that changes its plan (wakes the "
    "parent). kind `progress`: a milestone of a long task; it is only recorded for the parent's status view "
    "and never interrupts the parent, so send at most about one every ten minutes."
)

SCHEMA = {
    "type": "object",
    "properties": {
        "message": {"type": "string", "description": "What the parent needs to know, self-contained."},
        "kind": {"type": "string", "enum": list(KINDS), "description": (
            "question: blocked until the parent answers. finding: the parent must act on it now. "
            "progress: a milestone, recorded only.")},
    },
    "required": ["message", "kind"],
    "additionalProperties": False,
}

NOTE_BULLET = (
    "- `notify_parent` tells the parent something before the turn ends, without ending it. Most turns\n"
    "  need it not at all. `question` (you are blocked until the parent decides) and `finding` (it must\n"
    "  act on it now) wake the parent, which costs it a whole step: use them only then. `progress` is\n"
    "  only recorded where the parent can look; it never wakes the parent, so send it only for the\n"
    "  milestones of a long task, at most about one every ten minutes, never after every step. A\n"
    "  reply, if one comes, arrives as a new user message while you keep working."
)


def record(job: Job, arguments: dict, turn: object) -> tuple[str, bool]:
    """Record one `notify_parent` call in the job's journal; the reply for the subagent and whether it failed."""
    text = str(arguments.get("message") or "").strip()
    if not text:
        return "message is empty; nothing was sent", True
    kind = arguments.get("kind") if arguments.get("kind") in KINDS else "progress"
    clipped = len(text) > LIMIT
    pushed = kind in PUSHED_KINDS
    try:
        job.append_event("notify", push=pushed, turn=turn, kind=kind, message=text[:LIMIT], truncated=clipped)
        earlier = [] if pushed else [
            event for event in job.events() if event.get("type") == "notify" and event.get("kind") == "progress"]
    except (OSError, StoreError) as exc:
        return f"could not record it: {exc}", True
    if kind == "question":
        return ("Delivered to the parent agent. Its answer arrives as a new user message; continue with what "
                "does not depend on it."), False
    if kind == "finding":
        return "Delivered to the parent agent.", False
    reply = ("Recorded where the parent can look; it does not interrupt the parent. Send progress only for the "
             "milestones of a long task.")
    if len(earlier) > 1:
        since = _seconds_between(earlier[-2].get("at"), earlier[-1].get("at"))
        if since is not None and since < PROGRESS_EVERY:
            reply += (f" The last one was {since:.0f} seconds before: send progress at most about every "
                      f"{PROGRESS_EVERY / 60:.0f} minutes, and put what matters in your final answer.")
    return reply, False


def _seconds_between(first: object, second: object) -> float | None:
    try:
        return (datetime.fromisoformat(str(second).replace("Z", "+00:00"))
                - datetime.fromisoformat(str(first).replace("Z", "+00:00"))).total_seconds()
    except ValueError:
        return None
