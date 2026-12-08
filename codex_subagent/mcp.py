"""MCP binding of the common interface (stdio, newline-delimited JSON-RPC 2.0).

Tools mirror the CLI commands. A tool call that waits runs on its own thread,
so the server keeps answering while `codex_wait` (or `codex_start`/`codex_send`
under `--listen`) blocks.
"""
from __future__ import annotations

import copy
import json
import os
import secrets
import sys
import threading

from . import __version__, api, fmt
from .store import PLACEHOLDER_PARENT, Job

WAIT_DEFAULT = 45.0
WAIT_MAX = 3600.0
LISTEN_MAX = 86000.0

INSTRUCTIONS = (
    "Run Codex as a subagent. codex_start returns a job ID at once and the work continues in the "
    "background. The subagent pushes updates (its notify_parent messages, questions, the final "
    "answer of each turn). With the codex-subagent plugin they are delivered to you automatically; "
    "codex_wait only blocks until the next one. codex_send answers or redirects "
    "a job: it steers a running turn, or starts the next turn of the same thread."
)

def _schema(properties: dict, required: tuple[str, ...] = ()) -> dict:
    return {"type": "object", "properties": properties, "required": list(required), "additionalProperties": False}


_JOB = {"type": "string", "description": "The job's name, or its ID from codex_start, e.g. cx-1a2b3c4d."}

TOOLS = [
    {
        "name": "codex_start",
        "description": (
            "Start a Codex subagent on a task and return immediately with its job ID. Write the prompt "
            "as a complete brief: the subagent starts with no knowledge of this conversation. Choose its "
            "memory. Give it a name; the name works wherever a job is asked for."
        ),
        "inputSchema": _schema({
            "prompt": {"type": "string", "description": "The task, self-contained."},
            "home": {"type": "string", "description": "Codex home (account and config). `ABC` or `codex-ABC` means ~/.codex-ABC. Default: ~/.codex. See codex_homes."},
            "model": {"type": "string", "description": "Model ID from codex_models. Default: the home's configured model."},
            "effort": {"type": "string", "description": "Reasoning effort the model supports, e.g. low, medium, high."},
            "memory": {"type": "string", "description": (
                "The subagent's workspace memory: `inherit` (yours), `none`, or a memory profile from "
                "codex_memory_profiles. Pick what fits its task.")},
            "memory_workspace": {"type": "string", "description": "Directory whose memory store to use. Default: yours, else found from cwd."},
            "memory_mode": {"type": "string", "enum": ["mainline", "readonly"]},
            "compact_limit": {"type": ["integer", "string"], "description": "Auto-compact threshold in tokens, e.g. 400000 or \"400k\". Default: the home's setting."},
            "cwd": {"type": "string", "description": "Working directory of the subagent. Default: this server's directory."},
            "sandbox": {"type": "string", "enum": list(api.SANDBOXES), "description": "Default: the home's setting."},
            "approval_policy": {"type": "string", "enum": list(api.APPROVAL_POLICIES), "description": "Default: the home's setting."},
            "approvals": {"type": "string", "enum": ["decline", "ask"], "description": "When Codex asks for approval: decline (default) or push the request to you (answer with codex_answer)."},
            "instructions": {"type": "string", "description": "Extra developer instructions for the subagent."},
            "name": {"type": "string", "description": "A short name for the subagent, e.g. reviewer. Usable in place of the job ID."},
            "config": {"type": "object", "description": "Other Codex config overrides for this thread."},
            "turn_timeout": {"type": "number", "description": "Interrupt a turn after this many seconds. Default: no limit."},
        }, ("prompt", "memory", "name")),
    },
    {
        "name": "codex_wait",
        "description": (
            "Wait until a subagent pushes an update (progress, a question, a finished turn with its final "
            "answer) or no job is working any more. Returns each update once. With no job, listens to every "
            "job this session started. Call again while jobs are still working."
        ),
        "inputSchema": _schema({
            "job": _JOB,
            "timeout_seconds": {"type": "number", "description": f"Default {WAIT_DEFAULT:.0f}. Up to {WAIT_MAX:.0f} where the host runs this tool in the background."},
        }),
    },
    {
        "name": "codex_send",
        "description": (
            "Send a job another message. If its turn is running the message steers it (use this to answer "
            "a question it pushed); otherwise it starts the next turn in the same Codex thread, with its "
            "context intact."
        ),
        "inputSchema": _schema({
            "job": _JOB, "prompt": {"type": "string"},
            "queue": {"type": "boolean", "description": "Run after the current turn instead of steering it."},
        }, ("job", "prompt")),
    },
    {
        "name": "codex_status",
        "description": "Status, model, context usage and unread updates of one job, or of every job this session started.",
        "inputSchema": _schema({"job": _JOB}),
    },
    {
        "name": "codex_result",
        "description": "The full final answer of a job's finished turn (the latest by default).",
        "inputSchema": _schema({"job": _JOB, "turn": {"type": "integer"}}, ("job",)),
    },
    {
        "name": "codex_events",
        "description": "A job's journal: messages, commands it ran, file changes, compactions. For checking on a long job.",
        "inputSchema": _schema({"job": _JOB, "after": {"type": "integer", "description": "Only events after this number."}}, ("job",)),
    },
    {
        "name": "codex_cancel",
        "description": "Interrupt a job's running turn. The job stays usable; codex_send continues it.",
        "inputSchema": _schema({"job": _JOB}, ("job",)),
    },
    {
        "name": "codex_answer",
        "description": "Answer an approval request or question a job pushed (jobs started with approvals=ask).",
        "inputSchema": _schema({
            "job": _JOB, "request": {"type": "string", "description": "Request ID from the pushed update, e.g. r1."},
            "decision": {"type": "string", "enum": ["accept", "acceptForSession", "decline", "cancel"]},
            "text": {"type": "string", "description": "The answer, when the request is a question."},
        }, ("job", "request")),
    },
    {
        "name": "codex_homes",
        "description": "Codex homes on this machine (each is a separate account and configuration).",
        "inputSchema": _schema({}),
    },
    {
        "name": "codex_models",
        "description": "Models and reasoning efforts a Codex home offers.",
        "inputSchema": _schema({"home": {"type": "string"}}),
    },
    {
        "name": "codex_memory_profiles",
        "description": "The memory a subagent can be given here: inherit, none, or a profile of the workspace's store.",
        "inputSchema": _schema({"cwd": {"type": "string"}, "memory_workspace": {"type": "string"}}),
    },
]


# A host that runs tool calls in the background (agy, `background: always`) starts this server
# with `--listen`: `codex_start` and `codex_send` then stay open until the subagent reports, and
# these replace the descriptions that say otherwise. Schemas are the same in both modes.
LISTEN_INSTRUCTIONS = (
    "Run Codex as a subagent. codex_start runs in the background until the subagent reports (a "
    "question, progress or its final answer) and returns that report. A long call means the subagent "
    "is still working: do not cancel it; codex_status and codex_events, given its name, show its "
    "progress meanwhile. codex_send answers or redirects a job (it steers a running turn, or starts "
    "the next turn of the same thread) and likewise returns with the next report, unless another call "
    "is already listening to that job. codex_wait is rarely needed: it listens again without sending "
    "a message."
)

LISTEN_DESCRIPTIONS = {
    "codex_start": (
        "Start a Codex subagent on a task. The call runs in the background until the subagent reports "
        "(a question, progress or its final answer) and returns that report: a long call means it is "
        "still working, so do not cancel it. Carry on, or end your turn; you are woken with the report. "
        "Write the prompt as a complete brief: the subagent starts with no knowledge of this "
        "conversation. Choose its memory. Give it a name; codex_status and codex_events take the name "
        "while this call is still running."
    ),
    "codex_send": (
        "Send a job another message. If its turn is running the message steers it (use this to answer "
        "a question it pushed); otherwise it starts the next turn in the same Codex thread, with its "
        "context intact. Unless another call is already listening to the job, this call then runs in "
        "the background until the subagent's next report and returns it; do not cancel it while the "
        "subagent works."
    ),
    "codex_wait": (
        "Listen for a subagent's next update without sending it a message. Rarely needed: codex_start "
        "and codex_send already return with the next report. Use it when a subagent is still working "
        "after an update and you have nothing to send it."
    ),
}
LISTEN_JOB = "The job's name (usable while codex_start is still running), or its ID, e.g. cx-1a2b3c4d."


def instructions(listen: bool = False) -> str:
    return LISTEN_INSTRUCTIONS if listen else INSTRUCTIONS


def tools(listen: bool = False) -> list[dict]:
    """The tool list; under `--listen`, with the descriptions of calls that stay open."""
    if not listen:
        return TOOLS
    listed = copy.deepcopy(TOOLS)
    for tool in listed:
        tool["description"] = LISTEN_DESCRIPTIONS.get(tool["name"], tool["description"])
        job = tool["inputSchema"]["properties"].get("job")
        if job is not None:
            job["description"] = LISTEN_JOB
    return listed




class Server:
    def __init__(self, listen: bool = False) -> None:
        # Listen mode is for a host that runs these tool calls as background tasks and wakes the
        # agent when one completes (agy, `background: always`): starting or messaging a subagent is
        # then also the call that brings back its next update, so nothing else has to wait for it.
        self.listen = listen
        self.parent = os.environ.get("CODEX_SUBAGENT_PARENT") or f"{PLACEHOLDER_PARENT}{os.getpid()}-{secrets.token_hex(3)}"
        self.started: list[str] = []
        self._out = threading.Lock()

    def write(self, message: dict) -> None:
        with self._out:
            sys.stdout.write(json.dumps(message, ensure_ascii=False) + "\n")
            sys.stdout.flush()

    # -- tools -------------------------------------------------------------------

    def call(self, name: str, a: dict) -> str:
        if a.get("job"):
            a = dict(a, job=api.resolve(a["job"], self.started))
        if name == "codex_start":
            view = api.start(
                a["prompt"], cwd=a.get("cwd"), home=a.get("home"), model=a.get("model"), effort=a.get("effort"),
                memory_choice=a.get("memory"), memory_workspace=a.get("memory_workspace"),
                memory_mode=a.get("memory_mode"), compact_limit=a.get("compact_limit"), sandbox=a.get("sandbox"),
                approval_policy=a.get("approval_policy"), approvals=a.get("approvals") or "decline",
                developer_instructions=a.get("instructions"), config=a.get("config"), name=a.get("name"),
                turn_timeout=float(a.get("turn_timeout") or 0), parent=self.parent, host="mcp",
            )
            self.started.append(str(view["job"]))
            if self.listen:
                return self.heard(str(view["job"]), fmt.job_text(view))
            return fmt.job_text(view) + "\nIts questions and final answer will be delivered to you; you need not wait for them."
        if name == "codex_wait":
            timeout = min(WAIT_MAX, max(1.0, float(a.get("timeout_seconds") or WAIT_DEFAULT)))
            if a.get("job"):
                return fmt.wait_text(api.wait(a["job"], timeout=timeout))
            if not self.started:
                return "This session has started no job."
            return fmt.wait_text(self.wait_all(timeout))
        if name == "codex_send":
            view = api.send(a["job"], a["prompt"], queue=bool(a.get("queue")))
            if self.listen and not Job(str(view["job"])).listener_attached():
                return self.heard(str(view["job"]), fmt.job_text(view))
            return fmt.job_text(view)
        if name == "codex_status":
            if a.get("job"):
                return fmt.job_text(api.status(a["job"]))
            return "\n".join(fmt.job_text(api.status(job)) for job in self.started) or "This session has started no job."
        if name == "codex_result":
            value = api.result(a["job"], a.get("turn"))
            return value["final"] if value.get("final") is not None else str(value.get("note"))
        if name == "codex_events":
            value = api.events(a["job"], int(a.get("after") or 0))
            return "\n".join(
                f"{event['seq']}{'*' if event.get('push') else ''} {api.describe_event(event)}" for event in value["events"]
            ) or "No events."
        if name == "codex_cancel":
            return fmt.job_text(api.cancel(a["job"]))
        if name == "codex_answer":
            return fmt.job_text(api.answer(a["job"], a["request"], a.get("decision") or "decline", a.get("text")))
        if name == "codex_homes":
            return json.dumps(api.list_homes()["homes"], indent=1)
        if name == "codex_models":
            value = api.models(a.get("home"))
            return "\n".join(
                f"{m['model']}{' (default)' if m['default'] else ''}: efforts {', '.join(str(e) for e in m['efforts'])}"
                for m in value["models"] if not m["hidden"]
            )
        if name == "codex_memory_profiles":
            return fmt.profiles_text(api.memory_profiles(cwd=a.get("cwd"), memory_workspace=a.get("memory_workspace")))
        raise api.ApiError(f"unknown tool: {name}")

    def heard(self, job_id: str, first: str) -> str:
        """Stay with a job until it reports, and return the report with what the call itself did."""
        value = api.wait(job_id, timeout=LISTEN_MAX)
        lines = [first]
        if value["text"]:
            lines.append(value["text"])
        if value["working"]:
            lines.append("It is still working. codex_send answers it or gives it more to do and returns its next "
                         "update; codex_wait only listens.")
        else:
            lines += [fmt.job_text(view) for view in value["jobs"]]
        return "\n".join(lines)

    def wait_all(self, timeout: float) -> dict:
        """Wait on every job this server started, whoever has adopted them since."""
        import time
        deadline = time.monotonic() + timeout
        while True:
            pushes, views, working = [], [], []
            for job_id in self.started:
                value = api.wait(job_id, timeout=0.01)
                pushes += value["pushes"]
                views += value["jobs"]
                working += value["working"]
            if pushes or not working or time.monotonic() >= deadline:
                return {
                    "reason": "push" if pushes else ("timeout" if working else "no job is working"),
                    "text": api.render_pushes(pushes), "jobs": views, "working": working,
                }
            time.sleep(0.25)

    def handle_call(self, request_id: object, params: dict) -> None:
        arguments = params.get("arguments") if isinstance(params.get("arguments"), dict) else {}
        try:
            text, failed = self.call(str(params.get("name")), arguments), False
        except api.ApiError as exc:
            text, failed = f"error: {exc}", True
        except KeyError as exc:
            text, failed = f"error: missing argument {exc}", True
        except Exception as exc:
            text, failed = f"error: {type(exc).__name__}: {exc}", True
        self.write({"jsonrpc": "2.0", "id": request_id,
                    "result": {"content": [{"type": "text", "text": text}], "isError": failed}})

    # -- protocol ------------------------------------------------------------------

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
                    "serverInfo": {"name": "codex-subagent", "version": __version__},
                    "instructions": instructions(self.listen),
                }})
            elif method == "ping":
                self.write({"jsonrpc": "2.0", "id": request_id, "result": {}})
            elif method == "tools/list":
                self.write({"jsonrpc": "2.0", "id": request_id, "result": {"tools": tools(self.listen)}})
            elif method == "tools/call":
                threading.Thread(target=self.handle_call, args=(request_id, params), daemon=True).start()
            else:
                self.write({"jsonrpc": "2.0", "id": request_id,
                            "error": {"code": -32601, "message": f"method not found: {method}"}})
        return 0


def serve(listen: bool = False) -> int:
    return Server(listen).serve()
