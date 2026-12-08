"""Host hooks that put a subagent's pushes in front of its parent, for every kind of subagent.

The parent agent is never asked to listen. Delivery is the runtime's job, as it is for the hosts'
own subagents:

- while the parent works, a hook adds what was pushed at its next step (Claude Code and Codex
  `PostToolUse`/`UserPromptSubmit` as `additionalContext`, agy `PreInvocation` as a system step);
- when the parent ends its turn with a subagent still working, the `Stop` hook stays behind as
  the listener. Claude Code runs it in the background (`asyncRewake`) and wakes the agent when it
  exits with status 2. Codex has no background hook: there `Stop` holds the turn open until the
  subagent pushes, then continues the parent with the update (`decision: block`). agy has none
  either: there the background tool call that started or messaged the subagent brings back its
  report, and `Stop` holds the turn open only for a working subagent that no call is waiting on.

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

from .api import Api, ApiError
from .store import PLACEHOLDER_PARENT, StoreError

HOSTS = ("claude", "codex", "agy")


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


class HostPush:
    def __init__(self, api: Api, *, cli: str, start_tool: str, environment_prefix: str):
        self.api = api
        self.Job = api.Job
        self.cli = cli                    # e.g. codex-subagent
        self.start_tool = start_tool      # the MCP tool that starts a job, e.g. codex_start
        self.prefix = environment_prefix  # e.g. CODEX_SUBAGENT
        self.header = f"Updates from {api.TITLE} subagents you started (delivered once, by {cli}):\n"
        self.job_in_text = re.compile(r"\b" + re.escape(api.Job.PREFIX) + r"[0-9a-f]{8}\b")

    # -- what there is to deliver ----------------------------------------------------------

    def _message(self, parent: str) -> tuple[str, list[str]]:
        """Unread pushes of one parent as text, and the jobs that are still working."""
        if not self.Job.has_jobs(parent):
            return "", []
        value = self.api.inbox(parent)
        text = self.header + value["text"] if value["text"] else ""
        if text and value["active"]:
            text += "\nStill working: " + ", ".join(value["active"]) + "."
        return text, list(value["active"])

    def _cursor(self, parent: str) -> int:
        return sum(job.delivered() for job in self.Job.jobs_of(parent))

    def _working(self, parent: str) -> bool:
        return any(job.effective_status() in ("starting", "running") for job in self.Job.jobs_of(parent))

    def _unattended(self, parent: str) -> bool:
        """A subagent of this parent is working and no call is waiting to bring back its report."""
        return any(job.effective_status() in ("starting", "running") and not job.listener_attached()
                   for job in self.Job.jobs_of(parent))

    def _listen(self, parent: str, seconds: float, *, yield_to_others: bool = False, needed=lambda: True) -> str:
        """Stay until a subagent of this parent pushes, and return the push.

        Returns "" when no job is working any more, when the host is gone, when time is up, or
        (`yield_to_others`) when another channel delivered a push meanwhile and the parent has it.
        """
        deadline = time.monotonic() + seconds
        host = os.getppid()
        seen = self._cursor(parent)
        while True:
            if not _host_present(host):
                return ""
            text, active = self._message(parent)
            if text or not active or time.monotonic() >= deadline:
                return text
            if (yield_to_others and self._cursor(parent) != seen) or not needed():
                return ""
            time.sleep(0.4)

    def _listen_seconds(self) -> float:
        return float(os.environ.get(f"{self.prefix}_LISTEN", "86000"))

    def _adopt(self, parent: str, result: str, name: object, host: str) -> None:
        """Bind the job a start call created to the conversation that made the call.

        An MCP server cannot see which conversation called it; the host's hook can. The result names
        the job when the call has returned. A call that runs in the background has only been
        accepted so far; then the job is the newest unbound one with the name given in the call.
        """
        job_ids = list(dict.fromkeys(self.job_in_text.findall(result)))
        deadline = time.monotonic() + float(os.environ.get(f"{self.prefix}_ADOPT_WAIT", "4"))
        while not job_ids and isinstance(name, str) and name:
            unbound = []
            for job in self.Job.all_jobs():
                try:
                    record = job.read()
                except StoreError:
                    continue
                if record.get("name") == name and str(record.get("parent") or "").startswith(PLACEHOLDER_PARENT):
                    unbound.append((str(record.get("created") or ""), job.id))
            if unbound:
                job_ids = [max(unbound)[1]]
            elif time.monotonic() >= deadline:
                break
            else:
                time.sleep(0.2)
        for job_id in job_ids:
            try:
                self.api.adopt(job_id, parent, host)
            except ApiError:
                pass

    # -- Claude Code -------------------------------------------------------------------------

    def claude(self, event: str, payload: dict) -> dict | None:
        """Pushes for a parent that is working: added to its context at this step."""
        parent = payload.get("session_id")
        if not isinstance(parent, str) or not parent:
            return None
        if payload.get("agent_id"):
            return None  # A Claude Code subagent's own events; the job belongs to the session's main agent.
        text, _ = self._message(parent)
        if not text:
            return None
        return {"hookSpecificOutput": {"hookEventName": event, "additionalContext": text}}

    def claude_stop(self, payload: dict) -> str:
        """The parent ended its turn: listen in its place. A returned text wakes it (exit status 2)."""
        parent = payload.get("session_id")
        if not isinstance(parent, str) or not parent or payload.get("agent_id"):
            return ""
        if not self.Job.has_jobs(parent):
            return ""
        with self.Job.listener_lock(parent) as mine:
            if not mine:
                return ""  # The listener of an earlier turn is still there and will wake the agent.
            return self._listen(parent, self._listen_seconds())

    # -- Codex ---------------------------------------------------------------------------------

    def codex(self, event: str, payload: dict) -> dict | None:
        parent = payload.get("session_id")
        if not isinstance(parent, str) or not parent:
            return None
        if event == "PostToolUse" and self.start_tool in str(payload.get("tool_name") or ""):
            response = payload.get("tool_response")
            text = response if isinstance(response, str) else json.dumps(response, ensure_ascii=False)
            self._adopt(parent, text or "", None, "codex")
        if event in ("PostToolUse", "UserPromptSubmit"):
            text, _ = self._message(parent)
            if not text:
                return None
            return {"hookSpecificOutput": {"hookEventName": event, "additionalContext": text}}
        if event == "Stop":
            if not self.Job.has_jobs(parent):
                return None
            text, _ = self._message(parent)
            if not text and self._working(parent):
                # Codex cannot wake an idle agent later: hold the turn open while a subagent works.
                with self.Job.listener_lock(parent) as mine:
                    if mine:
                        text = self._listen(parent, self._listen_seconds(), yield_to_others=True)
            if text:
                return {"decision": "block", "reason": text}
        return None

    # -- Antigravity ---------------------------------------------------------------------------

    def agy(self, event: str, payload: dict) -> dict:
        parent = payload.get("conversationId")
        if not isinstance(parent, str) or not parent:
            return {}
        if event == "PostToolUse":
            call = payload.get("toolCall") if isinstance(payload.get("toolCall"), dict) else {}
            arguments = call.get("args") if isinstance(call.get("args"), dict) else {}
            # Eager MCP tools are called as mcp_<server>_<tool>; lazy ones through call_mcp_tool.
            tool = f"{call.get('name')} {arguments.get('ToolName')}"
            if self.start_tool in tool and not payload.get("error"):
                inner = arguments.get("Arguments", arguments)
                if isinstance(inner, str):
                    try:
                        inner = json.loads(inner)
                    except ValueError:
                        inner = {}
                name = inner.get("name") if isinstance(inner, dict) else None
                self._adopt(parent, str(payload.get("result") or ""), name, "agy")
            return {}
        if event == "PreInvocation":
            text, _ = self._message(parent)
            # No `metadata` on the step: agy 1.5.22 drops a step that has one.
            return {"injectSteps": [{"systemMessage": {"systemMessage": text}}]} if text else {}
        if event == "Stop":
            if payload.get("terminationReason") in ("USER_CANCELED", "ERROR", "MAX_TOKEN_BUDGET_EXCEEDED"):
                return {"decision": "stop"}
            # Normally the background call that started or messaged the subagent brings back its
            # report and agy wakes the agent itself. Only when nothing is waiting for a working
            # subagent does this hook keep the turn open: a hook cannot wake an idle agy agent later.
            text, _ = self._message(parent)
            if not text and self._unattended(parent):
                text = self._listen(parent, self._listen_seconds(), yield_to_others=True,
                                    needed=lambda: self._unattended(parent))
            if text:
                return {"decision": "continue", "reason": text}
            return {"decision": "stop"}
        return {}

    # -- entry point ---------------------------------------------------------------------------

    def main(self, host: str, event: str) -> int:
        neutral: dict | None = ({"decision": "stop"} if event == "Stop" else {}) if host == "agy" else None
        try:
            payload = json.loads(sys.stdin.read() or "null")
            if host == "claude" and event == "Stop":
                text = self.claude_stop(payload) if isinstance(payload, dict) else ""
                if text:
                    # Status 2 with the message on stderr: blocks the stop, or wakes the agent
                    # when Claude Code runs this hook in the background.
                    sys.stderr.write(text + "\n")
                    sys.stderr.flush()
                    return 2
                return 0
            handler = {"claude": self.claude, "codex": self.codex, "agy": self.agy}[host]
            output = handler(event, payload) if isinstance(payload, dict) else neutral
        except Exception:
            output = neutral
        if output is not None:
            sys.stdout.write(json.dumps(output, ensure_ascii=False) + "\n")
        return 0
