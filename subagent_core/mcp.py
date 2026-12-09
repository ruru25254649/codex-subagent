"""MCP binding of the common interface (stdio, newline-delimited JSON-RPC 2.0), for every kind.

Tools mirror the CLI commands, named `<prefix>_<operation>`. A tool call that waits runs on its
own thread, so the server keeps answering while `<prefix>_wait` (or, under `--listen`, a start or
send) blocks.

Who called is not always known here. A job's parent is, in this order: the kind's explicit
variable (`CODEX_SUBAGENT_PARENT`, ...); the calling conversation the request names in its `_meta`
(agy sends `antigravity.google/conversation_id`, which is sure; Codex sends `threadId`); the host's
own session variable in this server's environment (only the host given with `--host`); else a
placeholder unique to this server. All but the explicit one and agy's are provisional
(`parent_provisional` in the job record): the host's `PostToolUse` hook, which sees the call,
confirms or replaces them. Only a sure or a request-named parent has its updates delivered by the
hooks before that.

A host that runs tool calls in the background (agy, `background: always`) starts the server with
`--listen`: the start and send calls then stay open until the subagent reports, and the
descriptions that say otherwise are replaced. Schemas are the same in both modes. Every call that
completes wakes an agy agent, so the call that delivers brings every update of the parent's
subagents (see `subagent_core.family`); a call whose subagent's update went that way ends with it.

A kind subclasses `McpServer` with its names, the parameters only it has and its own tools.
"""
from __future__ import annotations

import copy
import json
import os
import secrets
import sys
import threading
import time
from types import ModuleType

from . import fmt
from .api import DECISIONS, ApiError
from .store import CALLER_GUESSED, CALLER_REPORTED, CALLER_UNKNOWN, PLACEHOLDER_PARENT

WAIT_DEFAULT = 1800.0
WAIT_MIN = 60.0     # a shorter wait only wakes the agent again for nothing
WAIT_MAX = 3600.0
RECHECK = 120.0     # a status asked again this soon, with nothing new, is polling
LISTEN_MAX = 86000.0
AGY_CALLER = "antigravity.google/conversation_id"


def schema(properties: dict, required: tuple[str, ...] = ()) -> dict:
    return {"type": "object", "properties": properties, "required": list(required), "additionalProperties": False}


def caller_in(request_meta: object) -> tuple[str | None, bool]:
    """The conversation an MCP request says it comes from (`params._meta`), and whether that is sure.

    agy 1.5.26 sends `antigravity.google/conversation_id`, the calling conversation itself, which is
    the one its hooks name (and `root_conversation_id`, the top one, which is not used). Codex 0.174
    sends `threadId` and `sessionId`, and `x-codex-turn-metadata.thread_id`; its hooks confirm them.
    """
    if not isinstance(request_meta, dict):
        return None, False
    sure = request_meta.get(AGY_CALLER)
    if isinstance(sure, str) and sure.strip():
        return sure.strip(), True
    turn = request_meta.get("x-codex-turn-metadata")
    candidates = [request_meta.get(key) for key in ("threadId", "sessionId", "conversationId")]
    if isinstance(turn, dict):
        candidates += [turn.get("thread_id"), turn.get("session_id")]
    for value in candidates:
        if isinstance(value, str) and value.strip():
            return value.strip(), False
    return None, False


class McpServer:
    NAME = ""             # server and plugin name, e.g. codex-subagent
    PREFIX = ""           # tool name prefix, e.g. codex
    TITLE = ""            # the subagent in prose, e.g. Codex, Antigravity (agy)
    PROCESS = ""          # what `stop` ends, e.g. Codex
    CONVERSATION = ""     # what a job continues, e.g. Codex thread
    JOINS = ""            # what a message does to a running turn: steers, joins
    PARENT_ENV = ""       # explicit parent ID for jobs this server starts
    EXAMPLE_ID = ""       # e.g. cx-1a2b3c4d
    VERSION = ""
    api: ModuleType       # the kind's api module
    fmt: ModuleType       # the kind's fmt module
    # What the agent of a host that has subagents of its own should know about choosing between
    # them and these, by host (`mcp --host`): added to the instructions and the start tool.
    HOST_NOTES: dict[str, str] = {}

    # -- what only a kind has ----------------------------------------------------------------

    @classmethod
    def start_properties(cls) -> dict:
        """Parameters of the start tool that only this kind has."""
        return {}

    @classmethod
    def send_properties(cls) -> dict:
        return {
            "model": {"type": "string", "description": "Switch the job to this model from this message on."},
            "effort": {"type": "string", "description": "Switch the effort from this message on."},
        }

    @classmethod
    def own_tools(cls) -> list[dict]:
        """Tools only this kind has (models, ...)."""
        return []

    def start_job(self, a: dict, launch: dict) -> dict:
        """Call the kind's `api.start` with the shared and its own parameters, and `launch`
        (parent, parent_provisional, host, meta) as keyword arguments."""
        raise NotImplementedError

    def call_own(self, name: str, a: dict) -> str | None:
        """Answer one of the kind's own tools; None when `name` is not one of them."""
        return None

    # -- descriptions --------------------------------------------------------------------------

    @classmethod
    def a_title(cls) -> str:
        return ("an " if cls.TITLE[:1].lower() in "aeiou" else "a ") + cls.TITLE

    @classmethod
    def instructions(cls, listen: bool = False) -> str:
        p = cls.PREFIX
        if listen:
            return (
                f"Run {cls.TITLE} as a subagent. {p}_start runs in the background until there is news (the "
                "subagent's question, an important finding or its final answer) and returns it, with every other "
                "update your subagents of any kind have. Routine progress does not wake you; "
                f"{p}_status shows it. A long call means the subagent is still working: do not cancel it, and do "
                f"not poll. {p}_send answers or redirects a job (it {cls.JOINS} a running turn, or starts the "
                f"next turn of the same {cls.CONVERSATION}) and likewise returns with the next report, unless "
                f"another call is already listening to that job. {p}_wait is rarely needed: it listens again "
                "without sending a message."
            )
        return (
            f"Run {cls.TITLE} as a subagent. {p}_start returns a job ID at once and the work continues in the "
            "background. The subagent's questions, important findings and the final answer of each turn are "
            f"delivered to you by themselves (with the {cls.NAME} plugin); routine progress is not, "
            f"{p}_status shows it. Do not wait or poll for them: no {p}_wait or {p}_status loop, no sleep. When "
            "you have nothing else to do, end your turn: the plugin keeps it open at no cost until a subagent "
            "reports, and continues you with every update there is. "
            f"{p}_send answers or redirects a job: it {cls.JOINS} a running turn, or starts the next turn of the "
            f"same {cls.CONVERSATION}."
        )

    @classmethod
    def listen_descriptions(cls) -> dict[str, str]:
        p = cls.PREFIX
        return {
            f"{p}_start": (
                f"Start {cls.a_title()} subagent on a task. The call runs in the background until there is news "
                "(its question, an important finding or its final answer) and returns it, with any other update "
                "your subagents have: a long call means it is still working, so do not cancel it. Carry on, or "
                "end your turn; you are woken with the news. Write the prompt as a complete brief: the subagent "
                "starts with no knowledge of this "
                f"conversation. Choose its memory. Give it a name; {p}_status and {p}_events take the name while "
                "this call is still running."
            ),
            f"{p}_send": (
                f"Send a job another message. If its turn is running the message {cls.JOINS} it (use this to "
                f"answer a question it pushed); otherwise it starts the next turn in the same {cls.CONVERSATION}, "
                "with its context intact. Unless another call is already listening to the job, this call then "
                "runs in the background until the subagent's next report and returns it; do not cancel it while "
                "the subagent works."
            ),
            f"{p}_wait": (
                f"Listen for a subagent's next update without sending it a message. Rarely needed: {p}_start "
                f"and {p}_send already return with the next report. Use it when a subagent is still working "
                "after an update and you have nothing to send it. Leave timeout_seconds out: it then runs until "
                "there is news."
            ),
        }

    @classmethod
    def listen_job(cls) -> str:
        return f"The job's name (usable while {cls.PREFIX}_start is still running), or its ID, e.g. {cls.EXAMPLE_ID}."

    @classmethod
    def tools(cls, listen: bool = False) -> list[dict]:
        """The tool list; under `--listen`, with the descriptions of calls that stay open."""
        p = cls.PREFIX
        job = {"type": "string", "description": f"The job's name, or its ID from {p}_start, e.g. {cls.EXAMPLE_ID}."}
        listed = [
            {
                "name": f"{p}_start",
                "description": (
                    f"Start {cls.a_title()} subagent on a task and return immediately with its job ID. Write the "
                    "prompt as a complete brief: the subagent starts with no knowledge of this conversation. "
                    "Choose its memory. Give it a name; the name works wherever a job is asked for."
                ),
                "inputSchema": schema({
                    "prompt": {"type": "string", "description": "The task, self-contained."},
                    "memory": {"type": "string", "description": (
                        "The subagent's workspace memory: `inherit` (yours), `none`, or a memory profile from "
                        f"{p}_memory_profiles. Pick what fits its task.")},
                    "name": {"type": "string", "description": "A short name for the subagent, e.g. reviewer. Usable in place of the job ID."},
                    **cls.start_properties(),
                    "memory_workspace": {"type": "string", "description": "Directory whose memory store to use. Default: yours, else found from cwd."},
                    "memory_mode": {"type": "string", "enum": ["mainline", "readonly"]},
                    "cwd": {"type": "string", "description": "Working directory of the subagent. Default: this server's directory."},
                    "approvals": {"type": "string", "enum": ["decline", "ask"], "description": (
                        f"When {cls.PROCESS} asks for approval: decline (default) or push the request to you "
                        f"(answer with {p}_answer).")},
                    "instructions": {"type": "string", "description": "Extra instructions for the subagent."},
                    "turn_timeout": {"type": "number", "description": "Interrupt a turn after this many seconds. Default: no limit."},
                    "meta": {"type": "object", "description": (
                        "Your own labels for the job, an object of string values (e.g. {\"ticket\": \"T-12\"}). "
                        "Kept with the job and shown by status as given; the subagent never sees them.")},
                }, ("prompt", "memory", "name")),
            },
            {
                "name": f"{p}_send",
                "description": (
                    f"Send a job another message. If its turn is running the message {cls.JOINS} it (use this to "
                    f"answer a question it pushed); otherwise it starts the next turn in the same "
                    f"{cls.CONVERSATION}, with its context intact."
                ),
                "inputSchema": schema({
                    "job": job, "prompt": {"type": "string"},
                    "queue": {"type": "boolean", "description": "Run after the current turn instead."},
                    **cls.send_properties(),
                }, ("job", "prompt")),
            },
            {
                "name": f"{p}_wait",
                "description": (
                    "Wait until your subagents, of any kind, have news (a question, an important finding, a "
                    "finished turn with its final answer) or the job stops working. Updates are delivered to you "
                    "without this, also when you end your turn, so never use it to poll. With no job, listens to "
                    "every job this session started."
                ),
                "inputSchema": schema({
                    "job": job,
                    "timeout_seconds": {"type": "number", "description": (
                        f"At least {WAIT_MIN:.0f}, default {WAIT_DEFAULT:.0f}, at most {WAIT_MAX:.0f}.")},
                }),
            },
            {
                "name": f"{p}_status",
                "description": ("Status, model, memory, context usage, latest progress note and unread updates of one "
                                "job, or of every job this session started. For a look when you need one, not to poll."),
                "inputSchema": schema({"job": job}),
            },
            {
                "name": f"{p}_result",
                "description": "The full final answer of a job's finished turn (the latest by default).",
                "inputSchema": schema({"job": job, "turn": {"type": "integer"}}, ("job",)),
            },
            {
                "name": f"{p}_events",
                "description": "A job's journal: its messages, commands and tool calls, file changes. For checking on a long job.",
                "inputSchema": schema({"job": job, "after": {"type": "integer", "description": "Only events after this number."}}, ("job",)),
            },
            {
                "name": f"{p}_cancel",
                "description": f"Interrupt a job's running turn. The job stays usable; {p}_send continues it.",
                "inputSchema": schema({"job": job}, ("job",)),
            },
            {
                "name": f"{p}_stop",
                "description": f"End a job's {cls.PROCESS} process. Its {cls.CONVERSATION} stays; {p}_send resumes it.",
                "inputSchema": schema({"job": job}, ("job",)),
            },
            {
                "name": f"{p}_answer",
                "description": "Answer an approval request or question a job pushed (jobs started with approvals=ask).",
                "inputSchema": schema({
                    "job": job, "request": {"type": "string", "description": "Request ID from the pushed update, e.g. r1."},
                    "decision": {"type": "string", "enum": list(DECISIONS)},
                    "text": {"type": "string", "description": "The answer, when the request is a question."},
                }, ("job", "request")),
            },
            {
                "name": f"{p}_memory_profiles",
                "description": "The memory a subagent can be given here: inherit, none, or a profile of the workspace's store.",
                "inputSchema": schema({"cwd": {"type": "string"}, "memory_workspace": {"type": "string"}}),
            },
            *cls.own_tools(),
        ]
        read_only = {f"{p}_{name}" for name in ("wait", "status", "result", "events", "memory_profiles", "models", "homes")}
        for tool in listed:
            # Hosts use these to decide which calls need the user's approval.
            tool["annotations"] = (
                {"readOnlyHint": True, "openWorldHint": False} if tool["name"] in read_only
                else {"readOnlyHint": False, "destructiveHint": tool["name"] in (f"{p}_cancel", f"{p}_stop"),
                      "openWorldHint": True}
            )
        if listen:
            overrides = cls.listen_descriptions()
            for tool in listed:
                tool["description"] = overrides.get(tool["name"], tool["description"])
                if "job" in tool["inputSchema"]["properties"]:
                    tool["inputSchema"]["properties"]["job"] = dict(job, description=cls.listen_job())
        return copy.deepcopy(listed)

    # -- one connection -------------------------------------------------------------------------

    def __init__(self, listen: bool = False, host: str | None = None) -> None:
        # Listen mode is for a host that runs these tool calls as background tasks and wakes the
        # agent when one completes (agy, `background: always`): starting or messaging a subagent is
        # then also the call that brings back its next update, so nothing else has to wait for it.
        self.listen = listen
        self.host = host
        explicit = (os.environ.get(self.PARENT_ENV) or "").strip()
        detected, _ = (None, None) if explicit else self.api.detect_parent(host)
        if explicit:
            self.parent, self.parent_provisional = explicit, None
        elif detected:
            self.parent, self.parent_provisional = detected, CALLER_GUESSED
        else:
            self.parent = f"{PLACEHOLDER_PARENT}{os.getpid()}-{secrets.token_hex(3)}"
            self.parent_provisional = CALLER_UNKNOWN
        self.started: list[str] = []
        self._checked: dict[tuple, tuple[float, tuple]] = {}
        self._out = threading.Lock()

    def host_note(self) -> str:
        return self.HOST_NOTES.get(self.host or "", "")

    def listed_tools(self) -> list[dict]:
        tools = self.tools(self.listen)
        note = self.host_note()
        for tool in tools:
            if note and tool["name"] == f"{self.PREFIX}_start":
                tool["description"] += " " + note
        return tools

    def write(self, message: dict) -> None:
        with self._out:
            sys.stdout.write(json.dumps(message, ensure_ascii=False) + "\n")
            sys.stdout.flush()

    def launch(self, a: dict, request_meta: object = None) -> dict:
        """Who a start call comes from, as `api.start` keywords, with the caller's `meta`."""
        parent, provisional = self.parent, self.parent_provisional
        named, sure = caller_in(request_meta)
        if provisional and named:
            parent, provisional = named, None if sure else CALLER_REPORTED
        return {"parent": parent, "parent_provisional": provisional, "host": self.host or "mcp", "meta": a.get("meta")}

    def call(self, name: str, a: dict, request_meta: object = None) -> str:
        api, p = self.api, self.PREFIX
        if a.get("job"):
            a = dict(a, job=api.resolve(a["job"], self.started))
        operation = name[len(p) + 1:] if name.startswith(p + "_") else ""
        if operation == "start":
            view = self.start_job(a, self.launch(a, request_meta))
            self.started.append(str(view["job"]))
            if self.listen:
                return self.heard(str(view["job"]), fmt.job_text(view))
            return fmt.job_text(view) + "\nIts questions and final answer will be delivered to you; you need not wait for them."
        if operation == "wait":
            longest = LISTEN_MAX if self.listen else WAIT_MAX
            timeout = min(longest, max(WAIT_MIN, float(a.get("timeout_seconds") or (longest if self.listen else WAIT_DEFAULT))))
            if a.get("job"):
                return fmt.wait_text(api.wait(a["job"], timeout=timeout))
            if not self.started:
                return "This session has started no job."
            return fmt.wait_text(api.wait(jobs=list(dict.fromkeys(self.started)), timeout=timeout))
        if operation == "send":
            view = api.send(a["job"], a["prompt"], queue=bool(a.get("queue")), model=a.get("model"),
                            effort=a.get("effort"))
            if self.listen and not api.API.Job(str(view["job"])).listener_attached():
                return self.heard(str(view["job"]), fmt.job_text(view))
            return fmt.job_text(view)
        if operation == "status":
            views = [api.status(a["job"])] if a.get("job") else [api.status(job) for job in dict.fromkeys(self.started)]
            if not views:
                return "This session has started no job."
            return "\n".join(fmt.job_text(view) for view in views) + self.polling(views)
        if operation == "result":
            value = api.result(a["job"], a.get("turn"))
            return value["final"] if value.get("final") is not None else str(value.get("note"))
        if operation == "events":
            value = api.events(a["job"], int(a.get("after") or 0))
            return "\n".join(
                f"{event['seq']}{'*' if event.get('push') else ''} {api.describe_event(event)}" for event in value["events"]
            ) or "No events."
        if operation in ("cancel", "stop"):
            return fmt.job_text(getattr(api, operation)(a["job"]))
        if operation == "answer":
            return fmt.job_text(api.answer(a["job"], a["request"], a.get("decision") or "decline", a.get("text")))
        if operation == "memory_profiles":
            return fmt.profiles_text(api.memory_profiles(cwd=a.get("cwd"), memory_workspace=a.get("memory_workspace")))
        own = self.call_own(name, a)
        if own is not None:
            return own
        raise ApiError(f"unknown tool: {name}")

    def heard(self, job_id: str, first: str) -> str:
        """Stay with a job until there is news, and return it with what the call itself did.

        The news is every settled update of the parent's subagents, of any kind (see
        `subagent_core.family`): whichever call or hook delivers first brings it all. When this
        job's update went that way, the call ends with a line saying so.
        """
        value = self.api.wait(job_id, timeout=LISTEN_MAX, defer=True)
        lines = [first]
        if value["text"]:
            lines.append(value["text"])
        if job_id in value["working"]:
            lines.append(f"It is still working. {self.PREFIX}_send answers it or gives it more to do and returns its "
                         f"next update; {self.PREFIX}_wait only listens.")
        else:
            if not value["text"]:
                lines.append("Its update has already reached you.")
            lines += [fmt.job_text(view) for view in value["jobs"]]
        return "\n".join(lines)

    def polling(self, views: list[dict]) -> str:
        """A note for an agent that asks for status again soon with nothing new: it is polling."""
        key = tuple(view["job"] for view in views)
        state = tuple(((view.get("live") or {}).get("last_seq"), view.get("status")) for view in views)
        now = time.monotonic()
        before = self._checked.get(key)
        self._checked[key] = (now, state)
        working = [view["job"] for view in views if view.get("status") in ("starting", "running")]
        if not working or not before or now - before[0] > RECHECK or before[1] != state:
            return ""
        return (f"\nNothing has changed since you looked {now - before[0]:.0f} seconds ago. Do not poll: when you "
                "have nothing else to do, end your turn. Questions, findings and final answers reach you by "
                "themselves; progress shows here when you need to look.")

    def handle_call(self, request_id: object, params: dict) -> None:
        arguments = params.get("arguments") if isinstance(params.get("arguments"), dict) else {}
        try:
            text, failed = self.call(str(params.get("name")), arguments, params.get("_meta")), False
        except ApiError as exc:
            text, failed = f"error: {exc}", True
        except KeyError as exc:
            text, failed = f"error: missing argument {exc}", True
        except Exception as exc:
            text, failed = f"error: {type(exc).__name__}: {exc}", True
        self.write({"jsonrpc": "2.0", "id": request_id,
                    "result": {"content": [{"type": "text", "text": text}], "isError": failed}})

    def serve(self) -> int:
        for raw in sys.stdin:
            raw = raw.strip()
            if not raw:
                continue
            try:
                message = json.loads(raw)
            except ValueError:
                continue
            if not isinstance(message, dict):
                continue
            method, request_id = message.get("method"), message.get("id")
            params = message.get("params") if isinstance(message.get("params"), dict) else {}
            if request_id is None:
                continue  # Notifications need no answer.
            if method == "initialize":
                self.write({"jsonrpc": "2.0", "id": request_id, "result": {
                    "protocolVersion": params.get("protocolVersion") or "2025-06-18",
                    "capabilities": {"tools": {}},
                    "serverInfo": {"name": self.NAME, "version": self.VERSION},
                    "instructions": "\n\n".join(filter(None, [self.instructions(self.listen), self.host_note()])),
                }})
            elif method == "ping":
                self.write({"jsonrpc": "2.0", "id": request_id, "result": {}})
            elif method == "tools/list":
                self.write({"jsonrpc": "2.0", "id": request_id, "result": {"tools": self.listed_tools()}})
            elif method == "tools/call":
                threading.Thread(target=self.handle_call, args=(request_id, params), daemon=True).start()
            else:
                self.write({"jsonrpc": "2.0", "id": request_id,
                            "error": {"code": -32601, "message": f"method not found: {method}"}})
        return 0
