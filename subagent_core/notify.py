"""The subagent's side of reporting: its `notify_parent` tool and what it is told about it, for every kind.

What a subagent sends falls in two classes. A `question` (it is blocked until the parent decides) and
a `finding` (something the parent must act on now) are *pushed*: they are delivered to the parent
and wake it. A `progress` note is only recorded: it shows in the job's status and journal for the
parent or a monitor to look at, and never interrupts the parent. The final answer of each turn is
pushed by the worker itself.
"""
from __future__ import annotations

from .store import Job, StoreError

LIMIT = 4000
KINDS = ("question", "finding", "progress")
PUSHED_KINDS = ("question", "finding")
PROGRESS_ENOUGH = 3   # progress notes in one turn; past this many the subagent is told to stop sending them

DESCRIPTION = (
    "Tell the parent agent that delegated this task something before your turn ends, without ending it. "
    "Your final answer reaches the parent by itself when the turn ends, so most turns need no other message. "
    "kind `question`: you are blocked until the parent decides (wakes the parent). kind `finding`: something "
    "the parent must act on now, such as a serious problem or a result that changes its plan (wakes the "
    "parent). kind `progress`: a milestone of a long task; it is only recorded for the parent's status view "
    "and never interrupts the parent, so send few."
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
    "  only recorded where the parent can look; it never reaches the parent by itself, so send it at\n"
    "  most for the milestones of a long task, never after every step. A reply, if one comes, arrives\n"
    "  as a new user message while you keep working."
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
        count = 0 if pushed else sum(  # this one included
            1 for event in job.events() if event.get("type") == "notify" and event.get("kind") == "progress"
            and event.get("turn") == turn)
    except (OSError, StoreError) as exc:
        return f"could not record it: {exc}", True
    if kind == "question":
        return ("Delivered to the parent agent. Its answer arrives as a new user message; continue with what "
                "does not depend on it."), False
    if kind == "finding":
        return "Delivered to the parent agent.", False
    reply = ("Recorded where the parent can look; it does not interrupt the parent. Send progress only for the "
             "milestones of a long task.")
    if count > PROGRESS_ENOUGH:
        reply += (f" That is {count} progress notes this turn: send no more of them, and put what matters in "
                  "your final answer.")
    return reply, False
