"""The subagent's end of a push: an MCP server agy runs for the job's session (stdio).

Its one tool, `notify_parent`, writes a pushed `notify` event straight into the job's journal and
answers at once, so the subagent keeps working while the parent is told.
"""
from __future__ import annotations

import json
import sys

from . import __version__
from .store import Job, StoreError

NOTIFY_LIMIT = 4000
KINDS = ("progress", "finding", "question")

TOOL = {
    "name": "notify_parent",
    "description": (
        "Send a message to the parent agent that delegated this task, without ending your turn. Use it for "
        "a milestone the parent is waiting on, a finding it should act on now, or a question that blocks you. "
        "Do not use it for the final answer: that is delivered automatically when your turn ends."
    ),
    "inputSchema": {
        "type": "object",
        "properties": {
            "message": {"type": "string", "description": "What the parent needs to know, self-contained."},
            "kind": {"type": "string", "enum": list(KINDS), "description": "`question` when you need an answer to continue."},
        },
        "required": ["message"],
        "additionalProperties": False,
    },
}


def call(job: Job, arguments: dict) -> tuple[str, bool]:
    text = str(arguments.get("message") or "").strip()
    if not text:
        return "message is empty; nothing was sent", True
    kind = arguments.get("kind") if arguments.get("kind") in KINDS else "progress"
    clipped = len(text) > NOTIFY_LIMIT
    try:
        turn = job.read().get("turns") or 0
        job.append_event("notify", push=True, turn=turn, kind=kind, message=text[:NOTIFY_LIMIT], truncated=clipped)
    except (OSError, StoreError) as exc:
        return f"could not deliver: {exc}", True
    reply = "Delivered to the parent agent."
    if kind == "question":
        reply += " Its answer arrives as a new user message; continue with what does not depend on it."
    return reply, False


def serve(job_id: str) -> int:
    job = Job(job_id)

    def write(message: dict) -> None:
        sys.stdout.write(json.dumps({"jsonrpc": "2.0", **message}, ensure_ascii=False) + "\n")
        sys.stdout.flush()

    for raw in sys.stdin:
        try:
            message = json.loads(raw)
        except ValueError:
            continue
        if not isinstance(message, dict) or message.get("id") is None:
            continue  # Notifications need no answer.
        method, request_id = message.get("method"), message["id"]
        params = message.get("params") if isinstance(message.get("params"), dict) else {}
        if method == "initialize":
            write({"id": request_id, "result": {
                "protocolVersion": params.get("protocolVersion") or "2025-06-18",
                "capabilities": {"tools": {}},
                "serverInfo": {"name": "agy-subagent", "version": __version__},
            }})
        elif method == "tools/list":
            write({"id": request_id, "result": {"tools": [TOOL]}})
        elif method == "tools/call":
            if params.get("name") != TOOL["name"]:
                text, failed = f"unknown tool {params.get('name')}", True
            else:
                arguments = params.get("arguments") if isinstance(params.get("arguments"), dict) else {}
                text, failed = call(job, arguments)
            write({"id": request_id, "result": {"content": [{"type": "text", "text": text}], "isError": failed}})
        elif method == "ping":
            write({"id": request_id, "result": {}})
        else:
            write({"id": request_id, "error": {"code": -32601, "message": f"method not found: {method}"}})
    return 0


if __name__ == "__main__":
    raise SystemExit(serve(sys.argv[1]))
