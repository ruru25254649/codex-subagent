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

A Stop is answered for all the parent's subagents of every kind, by one hook: the first that
takes the parent's listener lock, and only once per Stop (hosts that run their Stop hooks one
after another give the next hook the same payload; see `subagent_core.family`). What wakes the
parent brings every update there is, after updates that come close together have settled.

Every pushed event is claimed once from the job store, so two channels never both deliver it. A
hook must never break the host: any failure gives the host's neutral answer.

The hooks also bind a job started through the MCP server to the conversation that made the call,
which the server itself may not know (see `subagent_core.mcp`). A start call whose job cannot be
found yet (a background call that has only been accepted, a server still preparing memory) is
remembered as a claim and settled at that conversation's next hook event.
"""
from __future__ import annotations

import json
import os
import re
import select
import sys
import time

from . import family as families
from .api import Api, ApiError
from .store import CALLER_REPORTED, CLAIM_TTL, StoreError, unbound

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
        self.header = api.header()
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

    def family(self, parent: str) -> "families.Family":
        return families.Family({parent}, families.apis(self.api))

    def _listen(self, parent: str, seconds: float, *, yield_to_others: bool = False, stay=None,
                defer: bool = False) -> str:
        """Stay until a subagent of this parent, of any kind, has something for it, and return it all.

        Returns "" when no job is working any more (or `stay` says so), when the host is gone, when
        time is up, or (`yield_to_others`) when another channel delivered a push meanwhile.
        """
        family = self.family(parent)
        host = os.getppid()
        batches = family.listen(
            seconds, quiet=families.settle_seconds(self.prefix), present=lambda: _host_present(host),
            stay=stay or (lambda members, working: bool(working)), yield_to_others=yield_to_others,
            defer=lambda working: defer,
        )
        text = families.render(batches)
        working = family.working()
        if text and working:
            text += "\nStill working: " + ", ".join(working) + "."
        return text

    def _stop(self, parent: str, payload: dict, *, sequential: bool, **listening) -> str:
        """Answer one Stop for every subagent of the parent: deliver, or stay until there is something.

        One hook answers a Stop: hooks of other kinds that run alongside find the lock taken. On a
        host that runs a Stop's hooks one after another (`sequential`; its payload must then differ
        from one Stop to the next), those that come after find the Stop answered.
        """
        family = self.family(parent)
        if not family.members():
            return ""
        event = families.stop_event(payload) if sequential else None
        if event and family.stop_answered(event):
            return ""
        with family.stop_lock() as mine:
            if not mine:
                return ""  # Another hook (an earlier turn's listener, or another kind's) has it.
            try:
                return self._listen(parent, self._listen_seconds(), **listening)
            finally:
                if event:
                    family.mark_stop(event)

    def _listen_seconds(self) -> float:
        return float(os.environ.get(f"{self.prefix}_LISTEN", "86000"))

    def _unbound_named(self, parent: str, name: str, since: float) -> str | None:
        """The newest job called `name`, created since `since` (epoch seconds), that no host hook has
        bound yet and that may be `parent`'s. A job whose start request named another conversation
        is that one's, not a candidate.
        """
        since_text = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(since))  # job records keep seconds
        found = []
        for job in self.Job.all_jobs():
            try:
                record = job.read()
            except StoreError:
                continue
            if record.get("name") != name or not unbound(record) or str(record.get("created") or "") < since_text:
                continue
            if record.get("parent_provisional") == CALLER_REPORTED and record.get("parent") != parent:
                continue
            found.append((str(record.get("created") or ""), job.id))
        return max(found)[1] if found else None

    def _bind(self, job_ids: list[str], parent: str, host: str) -> None:
        for job_id in job_ids:
            try:
                self.api.adopt(job_id, parent, host)
            except ApiError:
                pass  # It belongs to a parent that was sure already.

    def _adopt(self, parent: str, result: str, name: object, host: str, *, wait: float = 0.0,
               remember: bool = False) -> None:
        """Bind the job a start call created to the conversation that made the call.

        The result names the job when the call has returned, even when it failed after creating
        it. A call that runs in the background has only been accepted so far; then the job is the
        newest unbound one with the name given in the call, once it exists. If it does not exist
        within `wait` seconds and the call is still `remember`ed as pending, it is settled at a
        later hook event.
        """
        job_ids = list(dict.fromkeys(self.job_in_text.findall(result)))
        if job_ids or not isinstance(name, str) or not name:
            self._bind(job_ids, parent, host)
            return
        deadline = time.monotonic() + wait
        while True:
            # A job of this call was created moments ago; an older one of the same name is not it.
            job_id = self._unbound_named(parent, name, time.time() - CLAIM_TTL)
            if job_id:
                self._bind([job_id], parent, host)
                return
            if time.monotonic() >= deadline:
                break
            time.sleep(0.2)
        if remember:
            try:
                self.Job.add_claim(parent, name, host)
            except (OSError, StoreError):
                pass

    def _settle_claims(self, parent: str) -> None:
        """Bind the jobs of earlier start calls of this parent that have appeared since."""
        claims = self.Job.claims(parent)
        if not claims:
            return
        settled = []
        for claim in claims:
            at = float(claim.get("at") or 0)
            if time.time() - at > CLAIM_TTL:
                settled.append(claim)
                continue
            # Only a job created after the call was made.
            job_id = self._unbound_named(parent, str(claim.get("name")), at - 1)
            if job_id:
                self._bind([job_id], parent, str(claim.get("host") or ""))
                settled.append(claim)
        if settled:
            self.Job.drop_claims(parent, settled)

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
        return self._stop(parent, payload, sequential=False)  # Claude Code runs a Stop's hooks in parallel.

    # -- Codex ---------------------------------------------------------------------------------

    def codex(self, event: str, payload: dict) -> dict | None:
        parent = payload.get("session_id")
        if not isinstance(parent, str) or not parent:
            return None
        self._settle_claims(parent)
        if event == "PostToolUse" and self.start_tool in str(payload.get("tool_name") or ""):
            response = payload.get("tool_response")
            text = response if isinstance(response, str) else json.dumps(response, ensure_ascii=False)
            # Codex returns from the call only when the server has answered, and the answer names
            # the job whenever one was created, even when starting it failed.
            self._adopt(parent, text or "", None, "codex")
        if event in ("PostToolUse", "UserPromptSubmit"):
            text, _ = self._message(parent)
            if not text:
                return None
            return {"hookSpecificOutput": {"hookEventName": event, "additionalContext": text}}
        if event == "Stop":
            # Codex cannot wake an idle agent later: hold the turn open while a subagent works.
            # Whether Codex runs a Stop's hooks in parallel is not documented; its payload names the turn.
            text = self._stop(parent, payload, sequential="turn_id" in payload, yield_to_others=True)
            if text:
                return {"decision": "block", "reason": text}
        return None

    # -- Antigravity ---------------------------------------------------------------------------

    def agy(self, event: str, payload: dict) -> dict:
        parent = payload.get("conversationId")
        if not isinstance(parent, str) or not parent:
            return {}
        self._settle_claims(parent)
        if event == "PostToolUse":
            call = payload.get("toolCall") if isinstance(payload.get("toolCall"), dict) else {}
            arguments = call.get("args") if isinstance(call.get("args"), dict) else {}
            # Eager MCP tools are called as mcp_<server>_<tool>; lazy ones through call_mcp_tool.
            tool = f"{call.get('name')} {arguments.get('ToolName')}"
            if self.start_tool in tool:
                # Also a call that failed: it may have created its job before failing.
                inner = arguments.get("Arguments", arguments)
                if isinstance(inner, str):
                    try:
                        inner = json.loads(inner)
                    except ValueError:
                        inner = {}
                name = inner.get("name") if isinstance(inner, dict) else None
                result = f"{payload.get('result') or ''}\n{payload.get('error') or ''}"
                # A call that failed without naming a job created none: nothing to wait for.
                self._adopt(parent, result, name, "agy", remember=not payload.get("error"),
                            wait=float(os.environ.get(f"{self.prefix}_ADOPT_WAIT", "4")))
            return {}
        if event == "PreInvocation":
            text, _ = self._message(parent)
            # No `metadata` on the step: agy 1.5.22 drops a step that has one.
            return {"injectSteps": [{"systemMessage": {"systemMessage": text}}]} if text else {}
        if event == "Stop":
            if payload.get("terminationReason") in ("USER_CANCELED", "ERROR", "MAX_TOKEN_BUDGET_EXCEEDED"):
                return {"decision": "stop"}
            # Normally the background call that started or messaged the subagent brings back its
            # report and agy wakes the agent itself (not while a Stop hook runs, so this one yields
            # as soon as a call has delivered). Only when nothing is waiting for a working subagent
            # does it keep the turn open: a hook cannot wake an idle agy agent later.
            text = self._stop(parent, payload, sequential=True, yield_to_others=True, defer=True,
                              stay=lambda members, working: self.family(parent).unattended(members))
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
