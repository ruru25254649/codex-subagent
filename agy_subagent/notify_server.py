"""The subagent's end of a push: an MCP server agy runs for the job's session (stdio).

Its one tool, `notify_parent` (see `subagent_core.notify`), writes a `notify` event straight into the
job's journal and answers at once, so the subagent keeps working.
"""
from __future__ import annotations

import json
import sys

from subagent_core import notify

from . import __version__
from .store import Job, StoreError

TOOL = {"name": "notify_parent", "description": notify.DESCRIPTION, "inputSchema": notify.SCHEMA}


def call(job: Job, arguments: dict) -> tuple[str, bool]:
    try:
        turn = job.read().get("turns") or 0
    except StoreError as exc:
        return f"could not record it: {exc}", True
    return notify.record(job, arguments, turn)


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
