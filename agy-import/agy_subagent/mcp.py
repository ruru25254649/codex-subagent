"""MCP binding of the common interface (stdio, newline-delimited JSON-RPC 2.0), for Codex.

Codex runs MCP servers outside its command sandbox, so a subagent started here can reach the
network and agy's own files even when the parent's shell commands cannot. Tools mirror the CLI
commands. A tool call that waits runs on its own thread, so the server keeps answering while
`agy_wait` blocks.

Jobs start under a placeholder parent; the Codex `PostToolUse` hook binds each to the calling
session by the job ID in the result. (Codex also names its thread in `_meta`, but only the hook's
`session_id` is sure to be the one its other hooks deliver to.)

Codex passes an MCP server only a few environment variables; the plugin's `env_vars` adds the
memory and agy-subagent ones, so `inherit` sees the parent's memory profile.
"""
from __future__ import annotations

import json
import os
import secrets
import sys
import threading
import time

from . import __version__, api, fmt
from .store import PLACEHOLDER_PARENT
from .worker import DEFAULT_MODE, EFFORTS

WAIT_DEFAULT = 45.0
WAIT_MAX = 3600.0

INSTRUCTIONS = (
    "Run Antigravity (agy) as a subagent. agy_start returns a job ID at once and the work continues in the "
    "background. The subagent pushes updates (its notify_parent messages, questions, the final answer of each "
    "turn); with the agy-subagent plugin they are delivered to you automatically. agy_send answers or redirects "
    "a job: it joins a running turn, or starts the next turn of the same conversation."
)


def _schema(properties: dict, required: tuple[str, ...] = ()) -> dict:
    return {"type": "object", "properties": properties, "required": list(required), "additionalProperties": False}


_JOB = {"type": "string", "description": "The job's name, or its ID from agy_start, e.g. ag-1a2b3c4d."}

TOOLS = [
    {
        "name": "agy_start",
        "description": (
            "Start an Antigravity (agy) subagent on a task and return immediately with its job ID. Write the prompt "
            "as a complete brief: the subagent starts with no knowledge of this conversation. Choose its memory. "
            "Give it a name; the name works wherever a job is asked for."
        ),
        "inputSchema": _schema({
            "prompt": {"type": "string", "description": "The task, self-contained."},
            "memory": {"type": "string", "description": (
                "The subagent's workspace memory: `inherit` (yours), `none`, or a memory profile from "
                "agy_memory_profiles. Pick what fits its task.")},
            "name": {"type": "string", "description": "A short name for the subagent, e.g. reviewer. Usable in place of the job ID."},
            "model": {"type": "string", "description": "agy model from agy_models, e.g. gemini-4-neon. Default: agy's own."},
            "effort": {"type": "string", "enum": list(EFFORTS),
                       "description": "Thinking level. Which ones a model takes: agy_models. Default: the model's own."},
            "mode": {"type": "string", "enum": list(api.MODES), "description": (
                f"agy execution mode. Default: {DEFAULT_MODE} (edits and safe commands without asking, irreversible "
                "actions need approval); plan to have it plan first; default to ask per agy's permission settings.")},
            "memory_workspace": {"type": "string", "description": "Directory whose memory store to use. Default: yours, else found from cwd."},
            "memory_mode": {"type": "string", "enum": ["mainline", "readonly"]},
            "cwd": {"type": "string", "description": "Working directory of the subagent. Default: this server's directory."},
            "approvals": {"type": "string", "enum": ["decline", "ask"], "description": "When agy asks for permission: decline (default) or push the request to you (answer with agy_answer)."},
            "instructions": {"type": "string", "description": "Extra instructions for the subagent."},
            "turn_timeout": {"type": "number", "description": "Interrupt a turn after this many seconds. Default: no limit."},
        }, ("prompt", "memory", "name")),
    },
    {
        "name": "agy_send",
        "description": (
            "Send a job another message. If its turn is running the message joins that turn (use this to answer a "
            "question it pushed); otherwise it starts the next turn in the same agy conversation, with its context intact."
        ),
        "inputSchema": _schema({
            "job": _JOB, "prompt": {"type": "string"},
            "queue": {"type": "boolean", "description": "Run after the current turn instead of joining it."},
            "model": {"type": "string", "description": "Switch the job to this agy model from this message on."},
            "effort": {"type": "string", "enum": list(EFFORTS), "description": "Switch the thinking level from this message on."},
        }, ("job", "prompt")),
    },
    {
        "name": "agy_wait",
        "description": (
            "Wait until a subagent pushes an update or no job is working any more. Updates are normally delivered "
            "to you without this; use it only to block on purpose."
        ),
        "inputSchema": _schema({
            "job": _JOB,
            "timeout_seconds": {"type": "number", "description": f"Default {WAIT_DEFAULT:.0f}, at most {WAIT_MAX:.0f}."},
        }),
    },
    {
        "name": "agy_status",
        "description": "Status, model, memory, context usage and unread updates of one job, or of every job this session started.",
        "inputSchema": _schema({"job": _JOB}),
    },
    {
        "name": "agy_result",
        "description": "The full final answer of a job's finished turn (the latest by default).",
        "inputSchema": _schema({"job": _JOB, "turn": {"type": "integer"}}, ("job",)),
    },
    {
        "name": "agy_events",
        "description": "A job's journal: its messages, tool calls, plans. For checking on a long job.",
        "inputSchema": _schema({"job": _JOB, "after": {"type": "integer", "description": "Only events after this number."}}, ("job",)),
    },
    {
        "name": "agy_cancel",
        "description": "Interrupt a job's running turn. The job stays usable; agy_send continues it.",
        "inputSchema": _schema({"job": _JOB}, ("job",)),
    },
    {
        "name": "agy_stop",
        "description": "End a job's agy process. Its conversation stays; agy_send resumes it.",
        "inputSchema": _schema({"job": _JOB}, ("job",)),
    },
    {
        "name": "agy_answer",
        "description": "Answer a permission request a job pushed (jobs started with approvals=ask).",
        "inputSchema": _schema({
            "job": _JOB, "request": {"type": "string", "description": "Request ID from the pushed update, e.g. r1."},
            "decision": {"type": "string", "enum": ["accept", "acceptForSession", "decline", "cancel"]},
        }, ("job", "request", "decision")),
    },
    {
        "name": "agy_models",
        "description": "Models agy offers and the thinking levels each takes.",
        "inputSchema": _schema({}),
    },
    {
        "name": "agy_memory_profiles",
        "description": "The memory a subagent can be given here: inherit, none, or a profile of the workspace's store.",
        "inputSchema": _schema({"cwd": {"type": "string"}, "memory_workspace": {"type": "string"}}),
    },
]


READ_ONLY = {"agy_wait", "agy_status", "agy_result", "agy_events", "agy_models", "agy_memory_profiles"}
for _tool in TOOLS:
    # Hosts use these to decide which calls need the user's approval.
    _tool["annotations"] = (
        {"readOnlyHint": True, "openWorldHint": False} if _tool["name"] in READ_ONLY
        else {"readOnlyHint": False, "destructiveHint": _tool["name"] in ("agy_cancel", "agy_stop"), "openWorldHint": True}
    )


class Server:
    def __init__(self) -> None:
        self.parent = os.environ.get("AGY_SUBAGENT_PARENT") or f"{PLACEHOLDER_PARENT}{os.getpid()}-{secrets.token_hex(3)}"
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
        if name == "agy_start":
            view = api.start(
                a["prompt"], memory_choice=a.get("memory"), cwd=a.get("cwd"), model=a.get("model"),
                effort=a.get("effort"), mode=a.get("mode"), memory_workspace=a.get("memory_workspace"),
                memory_mode=a.get("memory_mode"), approvals=a.get("approvals") or "decline",
                instructions=a.get("instructions"), name=a.get("name"),
                turn_timeout=float(a.get("turn_timeout") or 0), parent=self.parent, host="mcp",
            )
            self.started.append(str(view["job"]))
            return fmt.job_text(view) + "\nIts questions and final answer will be delivered to you; you need not wait for them."
        if name == "agy_wait":
            timeout = min(WAIT_MAX, max(1.0, float(a.get("timeout_seconds") or WAIT_DEFAULT)))
            if a.get("job"):
                return fmt.wait_text(api.wait(a["job"], timeout=timeout))
            if not self.started:
                return "This session has started no job."
            return fmt.wait_text(self.wait_all(timeout))
        if name == "agy_send":
            return fmt.job_text(api.send(a["job"], a["prompt"], queue=bool(a.get("queue")), model=a.get("model"),
                                         effort=a.get("effort")))
        if name == "agy_status":
            if a.get("job"):
                return fmt.job_text(api.status(a["job"]))
            return "\n".join(fmt.job_text(api.status(job)) for job in self.started) or "This session has started no job."
        if name == "agy_result":
            value = api.result(a["job"], a.get("turn"))
            return value["final"] if value.get("final") is not None else str(value.get("note"))
        if name == "agy_events":
            value = api.events(a["job"], int(a.get("after") or 0))
            return "\n".join(
                f"{event['seq']}{'*' if event.get('push') else ''} {api.describe_event(event)}" for event in value["events"]
            ) or "No events."
        if name == "agy_cancel":
            return fmt.job_text(api.cancel(a["job"]))
        if name == "agy_stop":
            return fmt.job_text(api.stop(a["job"]))
        if name == "agy_answer":
            return fmt.job_text(api.answer(a["job"], a["request"], a.get("decision") or "decline"))
        if name == "agy_models":
            return fmt.models_text(api.models())
        if name == "agy_memory_profiles":
            return fmt.profiles_text(api.memory_profiles(cwd=a.get("cwd"), memory_workspace=a.get("memory_workspace")))
        raise api.ApiError(f"unknown tool: {name}")

    def wait_all(self, timeout: float) -> dict:
        """Wait on every job this server started, whoever has adopted them since."""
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
                    "serverInfo": {"name": "agy-subagent", "version": __version__},
                    "instructions": INSTRUCTIONS,
                }})
            elif method == "ping":
                self.write({"jsonrpc": "2.0", "id": request_id, "result": {}})
            elif method == "tools/list":
                self.write({"jsonrpc": "2.0", "id": request_id, "result": {"tools": TOOLS}})
            elif method == "tools/call":
                threading.Thread(target=self.handle_call, args=(request_id, params), daemon=True).start()
            else:
                self.write({"jsonrpc": "2.0", "id": request_id,
                            "error": {"code": -32601, "message": f"method not found: {method}"}})
        return 0


def serve() -> int:
    return Server().serve()
