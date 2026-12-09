#!/usr/bin/env python3
"""A scriptable stand-in for `codex app-server --listen stdio://`.

It speaks the subset of the protocol codex-subagent uses and records every
request it receives in $FAKE_CODEX_LOG. The prompt text selects behaviour:

    NOTIFY:<text>   call the notify_parent dynamic tool before answering (kind question when the
                    text has a "?", progress when it starts with "progress", else finding)
    APPROVAL        ask for a command approval and report the decision
    SLOW            keep the turn open until it is steered or interrupted
    COMPACT         report a context compaction
    CRASH           exit in the middle of the turn

memory-framework's Codex hooks are listed as installed and trusted unless $FAKE_CODEX_MEM_HOOKS is
`missing` or `untrusted`. With MEM_CODEX_HOOKS=1 the first prompt "injects" MEM_PROFILE's header into
the thread's rollout file, unless $FAKE_CODEX_MEM_INJECT is `0`.
"""
import json
import os
import sys
import threading
import time

LOG = os.environ.get("FAKE_CODEX_LOG")
THREADS = os.environ.get("FAKE_CODEX_THREADS", "/nonexistent")
out_lock = threading.Lock()
state = {"thread": None, "turn": 0, "active": None, "steered": [], "interrupted": False, "next": 1000, "replies": {}}


def log(entry):
    if LOG:
        with open(LOG, "a") as handle:
            handle.write(json.dumps(entry) + "\n")


def send(message):
    with out_lock:
        sys.stdout.write(json.dumps(message) + "\n")
        sys.stdout.flush()


def ask(method, params):
    state["next"] += 1
    request_id = state["next"]
    event = threading.Event()
    state["replies"][request_id] = [event, None]
    send({"id": request_id, "method": method, "params": params})
    event.wait(20)
    return state["replies"].pop(request_id)[1]


def message(text, phase):
    send({"method": "item/completed", "params": {"threadId": state["thread"], "turnId": state["active"],
                                                 "item": {"type": "agentMessage", "id": "m", "text": text, "phase": phase}}})


MEM_EVENTS = ("sessionStart", "userPromptSubmit", "preToolUse", "subagentStart", "postCompact")


def mem_hooks():
    mode = os.environ.get("FAKE_CODEX_MEM_HOOKS", "trusted")
    if mode == "missing":
        return []
    return [{"key": f"hooks.json:{event}:0:0", "eventName": event, "enabled": True,
             "command": f"/bin/sh -c 'if [ \"${{MEM_CODEX_HOOKS:-}}\" = \"1\" ]; then exec mem hook codex {event}; fi'",
             "trustStatus": "untrusted" if mode == "untrusted" and event == "userPromptSubmit" else "trusted"}
            for event in MEM_EVENTS]


def rollout(thread):
    return os.path.join(THREADS, f"rollout-{thread}.jsonl")


def run_turn(turn_id, prompt):
    thread = state["thread"]
    if os.environ.get("MEM_CODEX_HOOKS") == "1" and os.environ.get("FAKE_CODEX_MEM_INJECT") != "0" and state["turn"] == 1:
        with open(rollout(thread), "a") as handle:
            handle.write(json.dumps({"type": "hook", "text": f"# Workspace memory - profile `{os.environ.get('MEM_PROFILE')}`"}) + "\n")
    send({"method": "turn/started", "params": {"threadId": thread, "turn": {"id": turn_id, "status": "inProgress", "items": []}}})
    status, final = "completed", f"echo: {prompt}"
    if "NOTIFY:" in prompt:
        text = prompt.split("NOTIFY:", 1)[1].splitlines()[0].strip()
        reply = ask("item/tool/call", {"threadId": thread, "turnId": turn_id, "callId": "c1", "tool": "notify_parent",
                                       "arguments": {"message": text, "kind": "question" if "?" in text else "progress" if text.startswith("progress") else "finding"}})
        log({"tool_reply": reply})
    if "APPROVAL" in prompt:
        reply = ask("item/commandExecution/requestApproval",
                    {"threadId": thread, "turnId": turn_id, "itemId": "i1", "startedAtMs": 0, "command": "rm -rf build"})
        final = f"approval: {(reply or {}).get('decision')}"
    if "COMPACT" in prompt:
        send({"method": "item/completed", "params": {"threadId": thread, "turnId": turn_id, "item": {"type": "contextCompaction", "id": "k"}}})
        send({"method": "thread/compacted", "params": {"threadId": thread, "turnId": turn_id}})
    if "CRASH" in prompt:
        sys.stderr.write("fake codex: simulated crash\n")
        sys.stderr.flush()
        os._exit(7)
    if "SLOW" in prompt:
        deadline = time.time() + 20
        while time.time() < deadline and not state["steered"] and not state["interrupted"]:
            time.sleep(0.02)
        if state["interrupted"]:
            status, final = "interrupted", ""
        else:
            final = "steered: " + " | ".join(state["steered"])
    send({"method": "item/completed", "params": {"threadId": thread, "turnId": turn_id, "item": {
        "type": "commandExecution", "id": "x", "command": "true", "exitCode": 0, "status": "completed"}}})
    if final:
        message("working on it", "commentary")
        message(final, "final_answer")
    send({"method": "thread/tokenUsage/updated", "params": {"threadId": thread, "turnId": turn_id, "tokenUsage": {
        "total": {"totalTokens": 1200 * state["turn"], "inputTokens": 1000, "cachedInputTokens": 0, "outputTokens": 200, "reasoningOutputTokens": 0},
        "last": {"totalTokens": 1100, "inputTokens": 1000, "cachedInputTokens": 0, "outputTokens": 100, "reasoningOutputTokens": 0},
        "modelContextWindow": 258400}}})
    state["active"] = None
    send({"method": "turn/completed", "params": {"threadId": thread, "turn": {"id": turn_id, "status": status, "items": [], "error": None}}})


def thread_result(params, thread_id):
    config = params.get("config") or {}
    return {"thread": {"id": thread_id, "path": rollout(thread_id)}, "model": params.get("model") or "fake-default",
            "reasoningEffort": config.get("model_reasoning_effort") or "medium",
            "sandbox": {"type": params.get("sandbox") or "workspaceWrite"},
            "approvalPolicy": params.get("approvalPolicy") or "never",
            "serviceTier": tier_of(params)}


TIERS = {"default": "default", "fast": "priority", "priority": "priority", "flex": "flex"}


def tier_of(params):
    """The thread's tier, as Codex resolves it: the parameter, else the config, else the home's."""
    asked = params.get("serviceTier") or (params.get("config") or {}).get("service_tier") \
        or os.environ.get("FAKE_CODEX_HOME_TIER")
    return TIERS.get(asked) if asked else None


def main():
    if sys.argv[1:3] != ["app-server", "--listen"]:
        sys.stderr.write(f"fake codex: unexpected arguments {sys.argv[1:]}\n")
        return 2
    for raw in sys.stdin:
        try:
            request = json.loads(raw)
        except ValueError:
            continue
        method, request_id, params = request.get("method"), request.get("id"), request.get("params") or {}
        if method is None:
            entry = state["replies"].get(request_id)
            if entry:
                entry[1] = request.get("result", request.get("error"))
                entry[0].set()
            continue
        log({"method": method, "params": params, "codex_home": os.environ.get("CODEX_HOME"),
             "mem": {k: v for k, v in os.environ.items() if k.startswith(("MEM_", "MEMORY_"))},
             "leaked": sorted(k for k in os.environ if k.startswith(("CLAUDE_CODE_", "ANTIGRAVITY_", "CODEX_SUBAGENT_PARENT"))),
             "path": os.environ.get("PATH", ""), "cwd": os.getcwd()})
        if request_id is None:
            continue
        if method == "initialize":
            send({"id": request_id, "result": {"codexHome": os.environ.get("FAKE_CODEX_REPORT_HOME") or os.environ.get("CODEX_HOME"),
                                               "userAgent": "fake"}})
        elif method == "model/list":
            send({"id": request_id, "result": {"data": [
                {"id": "fake-default", "model": "fake-default", "displayName": "Fake", "isDefault": True, "hidden": False,
                 "defaultReasoningEffort": "medium", "serviceTiers": [{"id": "priority", "name": "Fast", "description": ""}],
                 "additionalSpeedTiers": ["fast"],
                 "supportedReasoningEfforts": [{"reasoningEffort": "low"}, {"reasoningEffort": "medium"}]},
                {"id": "fake-big", "model": "fake-big", "displayName": "Fake Big", "isDefault": False, "hidden": False,
                 "defaultReasoningEffort": "high", "supportedReasoningEfforts": [{"reasoningEffort": "high"}]},
            ], "nextCursor": None}})
        elif method == "hooks/list":
            send({"id": request_id, "result": {"data": [{"cwd": (params.get("cwds") or [""])[0], "hooks": mem_hooks()}]}})
        elif method == "config/read":
            send({"id": request_id, "result": {"config": {"developer_instructions": os.environ.get("FAKE_CODEX_USER_INSTRUCTIONS")}}})
        elif method == "thread/start":
            state["thread"] = "thread-" + os.urandom(4).hex()
            os.makedirs(THREADS, exist_ok=True)
            open(os.path.join(THREADS, state["thread"]), "w").close()
            open(rollout(state["thread"]), "a").close()
            send({"id": request_id, "result": thread_result(params, state["thread"])})
            asked = params.get("serviceTier")
            if asked and asked not in TIERS:
                send({"method": "warning", "params": {"threadId": state["thread"], "message": (
                    f"Configured service tier `{asked}` is not advertised as supported for model "
                    f"`{params.get('model') or 'fake-default'}` and will be omitted from requests.")}})
        elif method == "thread/resume":
            if not os.path.exists(os.path.join(THREADS, str(params.get("threadId")))):
                send({"id": request_id, "error": {"code": -32000, "message": "thread not found"}})
                continue
            state["thread"] = params["threadId"]
            send({"id": request_id, "result": thread_result(params, state["thread"])})
        elif method == "turn/start":
            state["turn"] += 1
            turn_id = f"turn-{state['turn']}"
            state.update(active=turn_id, steered=[], interrupted=False)
            send({"id": request_id, "result": {"turn": {"id": turn_id, "status": "inProgress", "items": []}}})
            threading.Thread(target=run_turn, args=(turn_id, params["input"][0]["text"]), daemon=True).start()
        elif method == "turn/steer":
            if params.get("expectedTurnId") != state["active"]:
                send({"id": request_id, "error": {"code": -32000, "message": "no active turn to steer"}})
                continue
            state["steered"].append(params["input"][0]["text"])
            send({"id": request_id, "result": {"turnId": state["active"]}})
        elif method == "turn/interrupt":
            state["interrupted"] = True
            send({"id": request_id, "result": {}})
        elif method == "thread/compact/start":
            send({"id": request_id, "result": {}})
            send({"method": "thread/compacted", "params": {"threadId": state["thread"], "turnId": "manual"}})
        else:
            send({"id": request_id, "error": {"code": -32601, "message": f"unknown method {method}"}})
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
