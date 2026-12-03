"""Host hooks: the subagent speaks, the host wakes the parent.

The parent agent is never asked to listen. Delivery is the runtime's job, as it
is for the hosts' own subagents:

- while the parent works, a hook adds what was pushed at its next step;
- when the parent ends its turn with a subagent still working, the `Stop` hook
  stays behind as the listener. Claude Code runs it in the background
  (`asyncRewake`) and wakes the agent when it exits with status 2. agy has no
  such hook: there the background tool call that started or messaged the
  subagent brings back its report, and the `Stop` hook holds the turn open
  only for a working subagent that no call is waiting on.

Every pushed event is claimed once from the job store, so two channels never
both deliver it. A hook must never break the host: any failure gives the
host's neutral answer.
"""
from __future__ import annotations

import json
import os
import re
import select
import sys
import time

from . import api, store

_JOB_IN_TEXT = re.compile(r"\bcx-[0-9a-f]{8}\b")
HEADER = "Updates from Codex subagents you started (delivered once, by codex-subagent):\n"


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


def _unattended(parent: str) -> bool:
    """A subagent of this parent is working and no call is waiting to bring back its report."""
    return any(job.effective_status() in ("starting", "running") and not job.listener_attached()
               for job in store.jobs_of(parent))


def _listen(parent: str, seconds: float, *, yield_to_others: bool = False, needed=lambda: True) -> str:
    """Stay until a subagent of this parent pushes, and return the push.

    Returns "" when no job is working any more, when the host is gone, when time
    is up, or (`yield_to_others`) when another channel delivered a push meanwhile
    and is waking the parent itself.
    """
    deadline = time.monotonic() + seconds
    host = os.getppid()
    seen = _cursor(parent)
    while True:
        if not _host_present(host):
            return ""
        text, active = _message(parent)
        if text or not active or time.monotonic() >= deadline:
            return text
        if (yield_to_others and _cursor(parent) != seen) or not needed():
            return ""
        time.sleep(0.4)


def _listen_seconds() -> float:
    return float(os.environ.get("CODEX_SUBAGENT_LISTEN", "86000"))


# -- Claude Code ---------------------------------------------------------------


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


# -- Antigravity -----------------------------------------------------------------


def _adopt(parent: str, result: str, arguments: dict) -> None:
    """Bind the job a `codex_start` call created to the conversation that made the call.

    The result names the job when the call has returned. A call that runs in the background has
    only been accepted so far; then the job is the newest unbound one with the name in the call.
    """
    job_ids = list(dict.fromkeys(_JOB_IN_TEXT.findall(result)))
    inner = arguments.get("Arguments", arguments)
    if isinstance(inner, str):
        try:
            inner = json.loads(inner)
        except ValueError:
            inner = {}
    name = inner.get("name") if isinstance(inner, dict) else None
    deadline = time.monotonic() + float(os.environ.get("CODEX_SUBAGENT_ADOPT_WAIT", "4"))
    while not job_ids and isinstance(name, str) and name:
        unbound = []
        for job in store.all_jobs():
            try:
                record = job.read()
            except store.StoreError:
                continue
            if record.get("name") == name and str(record.get("parent") or "").startswith(store.PLACEHOLDER_PARENT):
                unbound.append((str(record.get("created") or ""), job.id))
        if unbound:
            job_ids = [max(unbound)[1]]
        elif time.monotonic() >= deadline:
            break
        else:
            time.sleep(0.2)
    for job_id in job_ids:
        try:
            api.adopt(job_id, parent, "agy")
        except api.ApiError:
            pass


def agy(event: str, payload: dict) -> dict:
    parent = payload.get("conversationId")
    if not isinstance(parent, str) or not parent:
        return {}
    if event == "PostToolUse":
        call = payload.get("toolCall") if isinstance(payload.get("toolCall"), dict) else {}
        arguments = call.get("args") if isinstance(call.get("args"), dict) else {}
        # Eager MCP tools are called as mcp_<server>_<tool>; lazy ones through call_mcp_tool.
        tool = f"{call.get('name')} {arguments.get('ToolName')}"
        if "codex_start" in tool and not payload.get("error"):
            # The MCP server cannot know which conversation called it; the hook can.
            _adopt(parent, str(payload.get("result") or ""), arguments)
        return {}
    if event == "PreInvocation":
        text, _ = _message(parent)
        # No `metadata` on the step: agy 1.5.22 drops a step that has one.
        return {"injectSteps": [{"systemMessage": {"systemMessage": text}}]} if text else {}
    if event == "Stop":
        if payload.get("terminationReason") in ("USER_CANCELED", "ERROR", "MAX_TOKEN_BUDGET_EXCEEDED"):
            return {"decision": "stop"}
        # Normally the background call that started or messaged the subagent brings back its report
        # and agy wakes the agent itself. Only when nothing is waiting for a working subagent does
        # this hook keep the turn open, because a hook cannot wake an idle agy agent later.
        text, _ = _message(parent)
        if not text and _unattended(parent):
            text = _listen(parent, _listen_seconds(), yield_to_others=True, needed=lambda: _unattended(parent))
        if text:
            return {"decision": "continue", "reason": text}
        return {"decision": "stop"}
    return {}


def main(host: str, event: str) -> int:
    neutral: dict | None = None if host == "claude" else ({"decision": "stop"} if event == "Stop" else {})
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
        output = (claude if host == "claude" else agy)(event, payload) if isinstance(payload, dict) else neutral
    except Exception:
        output = neutral
    if output is not None:
        sys.stdout.write(json.dumps(output, ensure_ascii=False) + "\n")
    return 0
