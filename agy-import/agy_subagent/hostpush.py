"""Host hooks: the subagent speaks, the host wakes the parent.

The parent agent is never asked to listen. Delivery is the runtime's job, as it is for the hosts'
own subagents:

- while the parent works, a hook adds what was pushed at its next step (`PostToolUse`,
  `UserPromptSubmit`, as `additionalContext`);
- when the parent ends its turn with a subagent still working, the `Stop` hook stays behind as
  the listener. Claude Code runs it in the background (`asyncRewake`) and wakes the agent when it
  exits with status 2. Codex has no background hook: there `Stop` holds the turn open until the
  subagent pushes, then continues the parent with the update (`decision: block`).

Every pushed event is claimed once from the job store, so two channels never both deliver it. A
hook must never break the host: any failure gives the host's neutral answer.
"""
from __future__ import annotations

import json
import os
import re
import select
import sys
import time

from . import api, store

_JOB_IN_TEXT = re.compile(r"\bag-[0-9a-f]{8}\b")
HEADER = "Updates from agy subagents you started (delivered once, by agy-subagent):\n"


def _message(parent: str) -> tuple[str, list[str]]:
    """Unread pushes of one parent as text, and the jobs that are still working."""
    if not store.has_jobs(parent):
        return "", []
    value = api.inbox(parent)
    text = HEADER + value["text"] if value["text"] else ""
    if text and value["active"]:
        text += "\nStill working: " + ", ".join(value["active"]) + "."
    return text, list(value["active"])


def _host_present(started_under: int) -> bool:
    """False once the host that started this hook is gone; its output would reach nobody."""
    if os.getppid() != started_under:
        return False
    try:
        poller = select.poll()
        poller.register(2, 0)
        return not any(flags & (select.POLLERR | select.POLLNVAL) for _, flags in poller.poll(0))
    except (OSError, ValueError):
        return True


def _cursor(parent: str) -> int:
    return sum(job.delivered() for job in store.jobs_of(parent))


def _working(parent: str) -> bool:
    return any(job.effective_status() in ("starting", "running") for job in store.jobs_of(parent))


def _listen(parent: str, seconds: float, *, yield_to_others: bool = False) -> str:
    """Stay until a subagent of this parent pushes, and return the push.

    Returns "" when no job is working any more, when the host is gone, when time is up, or
    (`yield_to_others`) when another channel delivered a push meanwhile and the parent has it.
    """
    deadline = time.monotonic() + seconds
    host = os.getppid()
    seen = _cursor(parent)
    while True:
        if not _host_present(host):
            return ""
        text, _ = _message(parent)
        if text or not _working(parent) or time.monotonic() >= deadline:
            return text
        if yield_to_others and _cursor(parent) != seen:
            return ""
        time.sleep(0.4)


def _listen_seconds() -> float:
    return float(os.environ.get("AGY_SUBAGENT_LISTEN", "86000"))


# -- Claude Code -----------------------------------------------------------------


def claude(event: str, payload: dict) -> dict | None:
    """Pushes for a parent that is working: added to its context at this step."""
    parent = payload.get("session_id")
    if not isinstance(parent, str) or not parent:
        return None
    if payload.get("agent_id"):
        return None  # A Claude Code subagent's own events; the job belongs to the session's main agent.
    text, _ = _message(parent)
    if not text:
        return None
    return {"hookSpecificOutput": {"hookEventName": event, "additionalContext": text}}


def claude_stop(payload: dict) -> str:
    """The parent ended its turn: listen in its place. A returned text wakes it (exit status 2)."""
    parent = payload.get("session_id")
    if not isinstance(parent, str) or not parent or payload.get("agent_id"):
        return ""
    if not store.has_jobs(parent):
        return ""
    with store.listener_lock(parent) as mine:
        if not mine:
            return ""  # The listener of an earlier turn is still there and will wake the agent.
        return _listen(parent, _listen_seconds())


# -- Codex -------------------------------------------------------------------------


def _adopt(parent: str, payload: dict) -> None:
    """Bind the job an `agy_start` call created to the Codex session that made the call.

    The MCP server cannot see which session called it; the hook can, and the result names the job.
    """
    response = payload.get("tool_response")
    text = response if isinstance(response, str) else json.dumps(response, ensure_ascii=False)
    for job_id in dict.fromkeys(_JOB_IN_TEXT.findall(text or "")):
        try:
            api.adopt(job_id, parent, "codex")
        except api.ApiError:
            pass


def codex(event: str, payload: dict) -> dict | None:
    parent = payload.get("session_id")
    if not isinstance(parent, str) or not parent:
        return None
    if event == "PostToolUse":
        if "agy_start" in str(payload.get("tool_name") or ""):
            _adopt(parent, payload)
    if event in ("PostToolUse", "UserPromptSubmit"):
        text, _ = _message(parent)
        if not text:
            return None
        return {"hookSpecificOutput": {"hookEventName": event, "additionalContext": text}}
    if event == "Stop":
        if not store.has_jobs(parent):
            return None
        text, _ = _message(parent)
        if not text and _working(parent):
            # Codex cannot wake an idle agent later: hold the turn open while a subagent works.
            with store.listener_lock(parent) as mine:
                if mine:
                    text = _listen(parent, _listen_seconds(), yield_to_others=True)
        if text:
            return {"decision": "block", "reason": text}
    return None


def main(host: str, event: str) -> int:
    try:
        payload = json.loads(sys.stdin.read() or "null")
        if host == "claude" and event == "Stop":
            text = claude_stop(payload) if isinstance(payload, dict) else ""
            if text:
                # Status 2 with the message on stderr: blocks the stop, or wakes the agent
                # when Claude Code runs this hook in the background.
                sys.stderr.write(text + "\n")
                sys.stderr.flush()
                return 2
            return 0
        handler = claude if host == "claude" else codex
        output = handler(event, payload) if isinstance(payload, dict) else None
    except Exception:
        output = None
    if output is not None:
        sys.stdout.write(json.dumps(output, ensure_ascii=False) + "\n")
    return 0
