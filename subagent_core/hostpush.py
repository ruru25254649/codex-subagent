"""Host hooks that put a subagent's pushes in front of its parent, for every kind of subagent.

The parent agent is never asked to listen. Delivery is the runtime's job, as it is for the hosts'
own subagents:

- while the parent works, a hook adds what was pushed at its next step (Claude Code and Codex
  `PostToolUse`/`UserPromptSubmit` as `additionalContext`, agy `PreInvocation` as a system step);
- when the parent ends its turn with a subagent still working, something must wake it later.
  Claude Code: one hook stays behind in the background (`asyncRewake`) and wakes the agent when
  it exits with status 2. agy: the start, send and answer calls themselves, which agy runs in the
  background and the server leaves open as doorbells until there is news (see
  `subagent_core.bells`); its `PreInvocation` hook then hands the news over, and `Stop` lets the
  turn end. Codex has no background hook that can wake an idle agent: there `Stop` holds the
  turn open until the subagent pushes, then continues the parent with the update. So does agy's
  when nothing else is listening and the agent, told so, did not open a doorbell (`<prefix>_wait`).

Starting, messaging or answering a subagent is not a reason to call the parent's model again: the
work goes on elsewhere. When a reply of the parent consists only of such calls and none of them
failed, the hooks end the turn there instead of letting the host give the model their receipts
(Claude Code: `PostToolUse` with `continue: false`, and a background `PostToolUse` hook takes over
as the listener, since no `Stop` hook runs after that; agy: `PostInvocation` with
`terminationBehavior: terminate`, from the tool calls of the step in agy's transcript). Codex
cannot: `continue: false` from `PostToolUse` only replaces the call's output for the model (and
its models call tools from code mode's `exec` script). A reply that also did something else, or a
call that failed, goes back to the model as usual. Claude Code does this only in an interactive
session (`CLAUDE_CODE_ENTRYPOINT=cli`): `claude -p` ends when the turn does. `SUBAGENTS_NEUTRAL=0`
turns it off; `SUBAGENTS_NEUTRAL=1` does it in any Claude Code session.

One hook listens for a parent at a time: the one that takes the parent's listener lock (see
`subagent_core.family`), for every kind; hosts that run a Stop's hooks one after another give the
next hook the same payload, and that one finds the Stop answered. What wakes the parent brings
every update there is, after updates that come close together have settled, and the latest
progress of the subagents still working, when the parent has not seen it yet.

Every pushed event is claimed once from the job store, so two channels never both deliver it. A
hook must never break the host: any failure gives the host's neutral answer.

The hooks also bind a job started through the MCP server to the conversation that made the call,
which the server itself may not know (see `subagent_core.mcp`), and note when the user spoke to
the parent (see `subagent_core.marks`).
"""
from __future__ import annotations

import json
import os
import re
import select
import sys
import time
from pathlib import Path

from . import bells as doorbells
from . import family as families
from . import marks
from .api import Api, ApiError
from .store import CALLER_REPORTED, CLAIM_TTL, StoreError, unbound

HOSTS = ("claude", "codex", "agy")
NEUTRAL_OPERATIONS = ("start", "send", "answer")
AGY_NEUTRAL = (*NEUTRAL_OPERATIONS, "wait")   # agy's doorbells (`mcp --bells`)
TRANSCRIPT_WAIT = 4.0   # how long Claude Code may take to write the reply that made a call
AGY_TRANSCRIPT_WAIT = 1.0   # how long agy may take to write the step whose model call just ended
DOORBELL_WAIT = 2.0     # how long agy's Stop allows a server to hang the doorbell of a call just made
REST_WAIT = 10.0        # how long the background listener waits for the turn to be ended for it
TRANSCRIPT_TAIL = 1 << 20
STOP_REASON = "Subagent at work: Claude continues when it reports (type to go on meanwhile)."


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


def neutral_enabled() -> bool:
    return os.environ.get("SUBAGENTS_NEUTRAL", "").strip().lower() not in ("0", "false", "no", "off")


def claude_neutral() -> bool:
    """Claude Code: only an interactive session (`claude -p` ends with the turn), unless forced."""
    forced = os.environ.get("SUBAGENTS_NEUTRAL", "").strip().lower() in ("1", "true", "yes", "on")
    return neutral_enabled() and (forced or os.environ.get("CLAUDE_CODE_ENTRYPOINT") == "cli")


def reply_tool_calls(transcript: object, tool_use_id: str, wait: float = TRANSCRIPT_WAIT) -> list[tuple[str, str]] | None:
    """The tool calls (ID, name) of the Claude Code reply that made `tool_use_id`, from its transcript.

    Claude Code writes the reply once it is complete, as one entry per content block, all with the
    message's ID and stop reason, and a moment after the calls may have run. None when the reply
    does not show up in time.
    """
    if not isinstance(transcript, str) or not transcript:
        return None
    deadline = time.monotonic() + wait
    found_at = None
    while True:
        entries = _tail_entries(Path(transcript))
        message_id = None
        for entry in entries:
            message = entry.get("message") if isinstance(entry.get("message"), dict) else {}
            content = message.get("content") if isinstance(message.get("content"), list) else []
            if any(isinstance(block, dict) and block.get("id") == tool_use_id for block in content) and message.get("stop_reason"):
                message_id = message.get("id")
        if message_id:
            if found_at is None:
                found_at = time.monotonic()  # Its other blocks are written right after; read once more.
            elif time.monotonic() - found_at >= 0.2:
                calls = []
                for entry in entries:
                    message = entry.get("message") if isinstance(entry.get("message"), dict) else {}
                    if message.get("id") != message_id or not isinstance(message.get("content"), list):
                        continue
                    calls += [(str(block.get("id")), str(block.get("name"))) for block in message["content"]
                              if isinstance(block, dict) and block.get("type") == "tool_use"]
                return list(dict.fromkeys(calls))
        if time.monotonic() >= deadline:
            return None
        time.sleep(0.05)


def agy_step_tools(transcript: object, first: object, wait: float = AGY_TRANSCRIPT_WAIT) -> list[str] | None:
    """The tools the agy model called at steps from `first` on (the `tool_calls` of the
    `PLANNER_RESPONSE` steps in its transcript), or None when no such step shows up in time."""
    if not isinstance(transcript, str) or not transcript or not isinstance(first, int):
        return None
    deadline = time.monotonic() + wait
    while True:
        names: list[str] | None = None
        for entry in _tail_entries(Path(transcript)):
            step = entry.get("step_index")
            if entry.get("type") != "PLANNER_RESPONSE" or not isinstance(step, int) or step < first:
                continue
            names = names or []
            for call in entry.get("tool_calls") or []:
                if not isinstance(call, dict):
                    continue
                arguments = call.get("args") if isinstance(call.get("args"), dict) else {}
                # Eager MCP tools are called as mcp_<server>_<tool>; lazy ones through call_mcp_tool.
                names.append(_json_text(arguments.get("ToolName")) or str(call.get("name") or ""))
        if names is not None:
            return names
        if time.monotonic() >= deadline:
            return None
        time.sleep(0.05)


def _json_text(value: object) -> str:
    """agy's transcript gives argument values JSON-encoded ('"agy_start"')."""
    if not isinstance(value, str):
        return ""
    try:
        decoded = json.loads(value)
    except ValueError:
        return value
    return decoded if isinstance(decoded, str) else value


def _tail_entries(path: Path) -> list[dict]:
    try:
        with open(path, "rb") as handle:
            handle.seek(0, os.SEEK_END)
            size = handle.tell()
            handle.seek(max(0, size - TRANSCRIPT_TAIL))
            data = handle.read()
    except OSError:
        return []
    lines = data.split(b"\n")
    if size > TRANSCRIPT_TAIL:
        lines = lines[1:]  # The first may be cut.
    entries = []
    for line in lines:
        try:
            value = json.loads(line)
        except ValueError:
            continue
        if isinstance(value, dict):
            entries.append(value)
    return entries


class HostPush:
    """The hooks of every host, for every kind; `api` is the kind whose command runs them."""

    def __init__(self, api: Api, **_ignored: object):
        self.api = api
        self.kinds = families.apis(api)
        self.prefix = api.ENV_PREFIX
        tools = "|".join(re.escape(kind.TOOL_PREFIX) for kind in self.kinds)
        self.neutral_tool = re.compile(rf"(?:^|_)({tools})_(?:{'|'.join(NEUTRAL_OPERATIONS)})$")
        self.agy_neutral_tool = re.compile(rf"(?:^|_)({tools})_(?:{'|'.join(AGY_NEUTRAL)})$")
        self.start_tool = re.compile(rf"(?:^|_)({tools})_start$")
        self.job_in_text = re.compile(r"\b(?:" + "|".join(re.escape(kind.Job.PREFIX) for kind in self.kinds) + r")[0-9a-f]{8}\b")

    # -- where things are ----------------------------------------------------------------------

    def roots(self) -> list[Path]:
        """The state roots of the kinds in use here."""
        return [kind.Job.state_root() for kind in self.kinds if kind.Job.state_root().is_dir()]

    def kind_of(self, tool_prefix_or_job: str):
        for kind in self.kinds:
            if tool_prefix_or_job in (kind.TOOL_PREFIX,) or tool_prefix_or_job.startswith(kind.Job.PREFIX):
                return kind
        return None

    def has_jobs(self, parent: str) -> bool:
        return any(kind.Job.has_jobs(parent) for kind in self.kinds)

    def family(self, parent: str) -> "families.Family":
        return families.Family({parent}, self.kinds)

    # -- what there is to deliver ----------------------------------------------------------------

    def _message(self, parent: str) -> str:
        """Every unread push of the parent's subagents, now (no settling: the parent is working)."""
        if not self.has_jobs(parent):
            return ""
        family = self.family(parent)
        text = families.render(family.claim())
        if text:
            still = families.still_working(family)
            text += ("\n" + still) if still else ""
        return text

    def _listen(self, parent: str, seconds: float, *, yield_to_others: bool = False, stay=None) -> str:
        """Stay until a subagent of this parent, of any kind, has something for it, and return it all.

        Returns "" when no job is working any more (or `stay` says so), when the host is gone, when
        time is up, or (`yield_to_others`) when another channel delivered a push meanwhile.
        """
        family = self.family(parent)
        host = os.getppid()
        batches = family.listen(
            seconds, quiet=families.settle_seconds(self.prefix), present=lambda: _host_present(host),
            stay=stay or (lambda members, working: bool(working)), yield_to_others=yield_to_others,
        )
        text = families.render(batches)
        if text:
            still = families.still_working(family)
            text += ("\n" + still) if still else ""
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

    # -- whose job it is -------------------------------------------------------------------------

    def _unbound_named(self, kind, parent: str, name: str, since: float) -> str | None:
        """The newest job of `kind` called `name`, created since `since` (epoch seconds), that no
        host hook has bound yet and that may be `parent`'s. A job whose start request named another
        conversation is that one's, not a candidate.
        """
        since_text = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(since))  # job records keep seconds
        found = []
        for job in kind.Job.all_jobs():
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
            kind = self.kind_of(job_id)
            if kind is None:
                continue
            try:
                kind.adopt(job_id, parent, host)
            except ApiError:
                pass  # It belongs to a parent that was sure already.

    def _adopt(self, kind, parent: str, result: str, name: object, host: str, *, wait: float = 0.0,
               remember: bool = False) -> None:
        """Bind the job a start call created to the conversation that made the call.

        The result names the job when the call has returned, even when it failed after creating
        it. Without it (a host whose hook does not see the result), the job is the newest unbound
        one with the name given in the call, once it exists. If it does not exist within `wait`
        seconds and the call is `remember`ed, it is settled at a later hook event.
        """
        job_ids = list(dict.fromkeys(self.job_in_text.findall(result)))
        if job_ids or kind is None or not isinstance(name, str) or not name:
            self._bind(job_ids, parent, host)
            return
        deadline = time.monotonic() + wait
        while True:
            # A job of this call was created moments ago; an older one of the same name is not it.
            job_id = self._unbound_named(kind, parent, name, time.time() - CLAIM_TTL)
            if job_id:
                self._bind([job_id], parent, host)
                return
            if time.monotonic() >= deadline:
                break
            time.sleep(0.2)
        if remember:
            try:
                kind.Job.add_claim(parent, name, host)
            except (OSError, StoreError):
                pass

    def _settle_claims(self, parent: str) -> None:
        """Bind the jobs of earlier start calls of this parent that have appeared since."""
        for kind in self.kinds:
            claims = kind.Job.claims(parent)
            if not claims:
                continue
            settled = []
            for claim in claims:
                at = float(claim.get("at") or 0)
                if time.time() - at > CLAIM_TTL:
                    settled.append(claim)
                    continue
                # Only a job created after the call was made.
                job_id = self._unbound_named(kind, parent, str(claim.get("name")), at - 1)
                if job_id:
                    self._bind([job_id], parent, str(claim.get("host") or ""))
                    settled.append(claim)
            if settled:
                kind.Job.drop_claims(parent, settled)

    def _adopt_from_response(self, parent: str, tool: str, response: object, host: str) -> None:
        """A host whose hook sees the call's result (Claude Code, Codex): it names the job, if one
        was created, even when starting it failed."""
        match = self.start_tool.search(tool)
        if not match:
            return
        text = response if isinstance(response, str) else json.dumps(response, ensure_ascii=False)
        self._adopt(self.kind_of(match.group(1)), parent, text or "", None, host)

    # -- Claude Code -------------------------------------------------------------------------

    def claude(self, event: str, payload: dict) -> dict | None:
        """Pushes for a parent that is working: added to its context at this step."""
        parent = payload.get("session_id")
        if not isinstance(parent, str) or not parent:
            return None
        if payload.get("agent_id"):
            return None  # A Claude Code subagent's own events; the job belongs to the session's main agent.
        if event == "UserPromptSubmit":
            marks.note_prompt(self.roots(), parent)
        if event == "PostToolUse":
            tool = str(payload.get("tool_name") or "")
            self._adopt_from_response(parent, tool, payload.get("tool_response"), "claude")
            if self.neutral_tool.search(tool) and self._claude_rests(parent, payload):
                return {"continue": False, "stopReason": STOP_REASON}
        text = self._message(parent)
        if not text:
            return None
        return {"hookSpecificOutput": {"hookEventName": event, "additionalContext": text}}

    def _claude_rests(self, parent: str, payload: dict) -> bool:
        """Whether this call ends the turn: its reply made only start, send and answer calls, all
        of them have succeeded, and a subagent of the parent is at work."""
        if not claude_neutral():
            return False
        call_id = payload.get("tool_use_id")
        roots = self.roots()
        if not isinstance(call_id, str) or marks.call_ok(roots, call_id) is not True:
            return False
        calls = reply_tool_calls(payload.get("transcript_path"), call_id)
        if not calls or call_id not in (cid for cid, _ in calls):
            return False
        if not all(self.neutral_tool.search(name) for _, name in calls):
            return False
        if not all(marks.call_ok(roots, cid) is True for cid, _ in calls):
            return False  # One is still running (its own hook decides) or failed (the model must see it).
        if not self.family(parent).members():
            return False
        marks.note_rest(roots, parent, call_id)
        return True

    def claude_listen_after(self, payload: dict) -> str:
        """The background hook of a start, send or answer call: once the call has ended the turn,
        it is the listener (no Stop hook runs then). A returned text wakes the agent."""
        parent = payload.get("session_id")
        call_id = payload.get("tool_use_id")
        if not isinstance(parent, str) or not parent or payload.get("agent_id") or not isinstance(call_id, str):
            return ""
        if not claude_neutral():
            return ""
        deadline = time.monotonic() + float(os.environ.get("SUBAGENTS_REST_WAIT") or REST_WAIT)
        while not marks.rested(self.roots(), parent, call_id):
            if time.monotonic() >= deadline:
                return ""  # The reply goes on; its Stop hook listens when it ends.
            time.sleep(0.1)
        return self._stop(parent, payload, sequential=False)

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
        if event == "UserPromptSubmit":
            marks.note_prompt(self.roots(), parent)
        if event == "PostToolUse":
            # Codex returns from the call only when the server has answered.
            self._adopt_from_response(parent, str(payload.get("tool_name") or ""), payload.get("tool_response"), "codex")
        if event in ("PostToolUse", "UserPromptSubmit"):
            text = self._message(parent)
            if not text:
                return None
            return {"hookSpecificOutput": {"hookEventName": event, "additionalContext": text}}
        if event == "Stop":
            # Codex cannot wake an idle agent later: hold the turn open while a subagent works.
            # Whether Codex runs a Stop's hooks in parallel is not documented; its payload names the turn.
            text = self._stop(parent, payload, sequential="turn_id" in payload)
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
            self._agy_tool_used(parent, payload)
            return {}
        if event == "PreInvocation":
            if payload.get("invocationNum") == 0:
                marks.note_prompt(self.roots(), parent)  # A turn starts with what the user said.
            marks.note_invocation(self.roots(), parent)
            text = self._message(parent)
            if text:
                note = self._nobody_listening(parent)
                text += ("\n" + note) if note else ""
            # No `metadata` on the step: agy 1.5.22 drops a step that has one.
            return {"injectSteps": [{"systemMessage": {"systemMessage": text}}]} if text else {}
        if event == "PostInvocation":
            return {"terminationBehavior": "terminate"} if self._agy_rests(parent, payload) else {}
        if event == "Stop":
            roots = self.roots()
            marks.note_stopped(roots, parent)  # Idle from here, unless this hook continues it.
            if payload.get("terminationReason") in ("USER_CANCELED", "ERROR", "MAX_TOKEN_BUDGET_EXCEEDED"):
                return {"decision": "stop"}
            if doorbells.capable(roots, parent):
                if self._doorbell_open(parent, payload):
                    return {"decision": "stop"}  # A doorbell wakes the parent when there is news.
                family = self.family(parent)
                members = family.members()
                if family.working(members) and not family.pending(members) and not payload.get("continuationActive"):
                    note = self._nobody_listening(parent)
                    if note:
                        return {"decision": "continue", "reason": note}
            # Nothing else will wake the agent: hold the turn open while a subagent works.
            text = self._stop(parent, payload, sequential=True)
            if text:
                return {"decision": "continue", "reason": text}
            return {"decision": "stop"}
        return {}

    def _doorbell_open(self, parent: str, payload: dict) -> bool:
        """Whether a doorbell of the parent is open. A call the model just made may not have reached
        its server yet when agy still runs background calls (`fullyIdle` false): allow it a moment."""
        deadline = time.monotonic() + (DOORBELL_WAIT if payload.get("fullyIdle") is False else 0.0)
        while True:
            if doorbells.hanging(self.roots(), parent):
                return True
            if time.monotonic() >= deadline:
                return False
            time.sleep(0.05)

    def _nobody_listening(self, parent: str) -> str:
        """For an agy parent whose servers hang doorbells: what to do when subagents still work and
        no doorbell is open for them, or ""."""
        roots = self.roots()
        if not doorbells.capable(roots, parent) or doorbells.hanging(roots, parent):
            return ""
        working = self.family(parent).working()
        if not working:
            return ""
        kind = self.kind_of(working[0]) or self.api
        return (f"Nothing is listening for the subagents still working ({', '.join(working)}): make one "
                f"{kind.TOOL_PREFIX}_wait call, alone or with your other start and send calls, so that their "
                "news wakes you; then end your turn if you have nothing else to do.")

    def _agy_tool_used(self, parent: str, payload: dict) -> None:
        call = payload.get("toolCall") if isinstance(payload.get("toolCall"), dict) else {}
        arguments = call.get("args") if isinstance(call.get("args"), dict) else {}
        # Eager MCP tools are called as mcp_<server>_<tool>; lazy ones through call_mcp_tool.
        tool = str(arguments.get("ToolName") or call.get("name") or "")
        failed = bool(payload.get("error"))
        # Every call, of any tool: PostInvocation must know what else the model did in the step.
        marks.note_step(self.roots(), parent, payload.get("stepIdx"), bool(self.neutral_tool.search(tool)), not failed)
        match = self.start_tool.search(tool)
        if match:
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
            self._adopt(self.kind_of(match.group(1)), parent, result, name, "agy", remember=not failed,
                        wait=float(os.environ.get(f"{self.prefix}_ADOPT_WAIT", "4")))

    def _agy_rests(self, parent: str, payload: dict) -> bool:
        """Whether the model call that just ran made only start, send, answer (and wait) calls, none
        of which failed, so that calling the model again for their receipts can be skipped.

        The calls of the step are read from agy's transcript: under `--bells` they are still running
        in the background when this hook runs, and their `PostToolUse` comes only when they end. A
        doorbell that fails is answered at once, and its answer wakes the parent anyway. Without a
        transcript, the calls `PostToolUse` noted (plugins before 0.8, which ran them in front).
        """
        first = payload.get("initialNumSteps")
        if not neutral_enabled() or not isinstance(first, int):
            return False
        roots = self.roots()
        tools = agy_step_tools(payload.get("transcriptPath"), first)
        if tools is not None:
            if not tools or not all(self.agy_neutral_tool.search(tool) for tool in tools):
                return False
        else:
            calls = marks.steps_from(roots, parent, first)
            if not calls or not all(call.get("neutral") and call.get("ok") for call in calls):
                return False
        failed = marks.failed_at(roots, parent)
        if failed and failed >= marks.invocation_at(roots, parent):
            return False  # The server answered one of them with an error.
        return bool(self.family(parent).members()) or doorbells.capable(roots, parent)

    # -- entry point ---------------------------------------------------------------------------

    def main(self, host: str, event: str) -> int:
        neutral: dict | None = ({"decision": "stop"} if event == "Stop" else {}) if host == "agy" else None
        try:
            payload = json.loads(sys.stdin.read() or "null")
            if host == "claude" and event in ("Stop", "PostToolUseListener"):
                if not isinstance(payload, dict):
                    text = ""
                elif event == "Stop":
                    text = self.claude_stop(payload)
                else:
                    text = self.claude_listen_after(payload)
                if text:
                    # Status 2 with the message on stderr: wakes the agent (the hook runs in the
                    # background), or blocks the stop.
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
