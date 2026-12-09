from __future__ import annotations

import io
import itertools
import json
import os
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

from agy_subagent import api, hostpush, mcp, store

REPOSITORY = Path(__file__).resolve().parents[1]
CLI = REPOSITORY / "bin" / "agy-subagent"
PLUGIN = REPOSITORY / "plugins" / "agy-subagent"
AGY_PLUGIN = REPOSITORY / "plugins" / "agy-subagent-agy"


STOPS = itertools.count()


def hook(monkeypatch, capsys, host: str, event: str, payload: dict):
    if event == "Stop":
        # Each call is another Stop of the host, whose payload differs from the last one's (agy's
        # executionNum, Codex's turn and last message); hooks of one Stop share theirs.
        payload = {"stop": next(STOPS), **payload}
    monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps(payload)))
    assert hostpush.main(host, event) == 0
    text = capsys.readouterr().out
    return json.loads(text) if text.strip() else None


def start(prompt: str, **options):
    options.setdefault("memory_choice", "none")
    options.setdefault("linger", 60)
    return api.start(prompt, **options)


# -- Claude Code hooks -------------------------------------------------------------


def test_claude_hooks_deliver_each_push_once(agy, monkeypatch, capsys):
    view = start("NOTIFY:tests are green", parent="session-1", name="checker")
    agy.settle(view["job"])
    assert hook(monkeypatch, capsys, "claude", "PostToolUse", {"session_id": "another-session"}) is None
    assert hook(monkeypatch, capsys, "claude", "PostToolUse", {"session_id": "session-1", "agent_id": "sub"}) is None
    output = hook(monkeypatch, capsys, "claude", "PostToolUse", {"session_id": "session-1"})
    context = output["hookSpecificOutput"]
    assert context["hookEventName"] == "PostToolUse"
    text = context["additionalContext"]
    assert text.startswith("Updates from agy subagents you started")
    assert f'agy subagent {view["job"]} "checker" reports a finding: tests are green' in text
    assert "finished turn 1 (completed" in text and "echo: NOTIFY:tests are green" in text
    assert hook(monkeypatch, capsys, "claude", "UserPromptSubmit", {"session_id": "session-1"}) is None


def stop_hook(host: str, session: str, **environment: str) -> subprocess.Popen:
    """A Stop hook as the host runs it: a process, JSON on stdin, verdict in its exit status or output."""
    process = subprocess.Popen([str(CLI), "hook", host, "Stop"], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                               stderr=subprocess.PIPE, text=True, env=dict(os.environ, **environment))
    process.stdin.write(json.dumps({"session_id": session, "hook_event_name": "Stop"}))
    process.stdin.close()
    return process


def test_claude_stop_hook_delivers_an_unread_push_at_once(agy):
    view = start("done", parent="session-2")
    agy.settle(view["job"])
    hook_process = stop_hook("claude", "session-2")
    assert hook_process.wait(timeout=10) == 2
    assert "echo: done" in hook_process.stderr.read() and hook_process.stdout.read() == ""
    again = stop_hook("claude", "session-2")  # Nothing unread and nothing working: the agent may stop.
    assert again.wait(timeout=10) == 0 and again.stderr.read() == ""


def test_claude_stop_hook_stays_as_the_listener_and_wakes_the_agent(agy):
    view = start("SLOW NOTIFY:need a decision", parent="session-3", name="builder")
    assert api.wait(view["job"], timeout=10)["reason"] == "push"  # The agent has heard the first message.
    listener = stop_hook("claude", "session-3")
    time.sleep(1.2)
    assert listener.poll() is None  # The subagent is working and silent; the listener stays.
    second = stop_hook("claude", "session-3")  # The agent stopped again meanwhile: one listener is enough.
    assert second.wait(timeout=10) == 0 and second.stderr.read() == ""
    api.send(view["job"], "go ahead")  # The subagent finishes: its answer wakes the agent.
    assert listener.wait(timeout=15) == 2
    text = listener.stderr.read()
    assert text.startswith("Updates from agy subagents you started") and "steered: go ahead" in text
    assert api.inbox("session-3")["pushes"] == []


def test_listener_leaves_without_taking_a_push_when_the_host_is_gone(agy):
    view = start("SLOW", parent="session-4")
    agy.settle(view["job"], "running")
    listener = stop_hook("claude", "session-4")
    time.sleep(0.8)
    listener.stderr.close()  # The host that would have been woken no longer reads.
    assert listener.wait(timeout=10) == 0
    api.send(view["job"], "finish")
    agy.settle(view["job"])
    assert [push["event"]["type"] for push in api.inbox("session-4")["pushes"]] == ["turn_completed"]


def test_hooks_never_break_the_host(agy, monkeypatch, capsys):
    for host, event in (("claude", "Stop"), ("claude", "PostToolUse"), ("codex", "Stop"), ("codex", "PostToolUse")):
        monkeypatch.setattr(sys, "stdin", io.StringIO("not json"))
        assert hostpush.main(host, event) == 0 and capsys.readouterr().out == ""


# -- Codex hooks ---------------------------------------------------------------------


def test_codex_hook_adopts_mcp_started_jobs_and_adds_their_pushes(agy, monkeypatch, capsys):
    view = start("NOTIFY:found the bug", parent="mcp-77-abc", host="mcp")
    agy.settle(view["job"])
    session = "019b0000-1111-2222-3333-444444444444"
    unrelated = {"session_id": session, "tool_name": "shell", "tool_response": view["job"]}
    assert hook(monkeypatch, capsys, "codex", "PostToolUse", unrelated) is None
    assert api.status(view["job"])["parent"] == "mcp-77-abc"
    payload = {"session_id": session, "tool_name": "mcp__agy-subagent__agy_start",
               "tool_response": {"content": [{"type": "text", "text": f"{view['job']}: running - memory none"}]}}
    output = hook(monkeypatch, capsys, "codex", "PostToolUse", payload)
    assert api.status(view["job"])["parent"] == session
    assert output["hookSpecificOutput"]["hookEventName"] == "PostToolUse"
    assert "reports a finding: found the bug" in output["hookSpecificOutput"]["additionalContext"]
    assert hook(monkeypatch, capsys, "codex", "UserPromptSubmit", {"session_id": session}) is None


def test_codex_stop_holds_the_turn_while_a_job_works_and_continues_with_its_report(agy, monkeypatch, capsys):
    session = "019b0000-aaaa-2222-3333-444444444444"
    assert hook(monkeypatch, capsys, "codex", "Stop", {"session_id": session}) is None  # No jobs: stop.
    view = start("SLOW", parent=session)
    agy.settle(view["job"], "running")
    monkeypatch.setenv("AGY_SUBAGENT_LISTEN", "0.6")
    assert hook(monkeypatch, capsys, "codex", "Stop", {"session_id": session}) is None  # Nothing in time.
    monkeypatch.setenv("AGY_SUBAGENT_LISTEN", "20")
    holder = stop_hook("codex", session)
    time.sleep(1.0)
    assert holder.poll() is None
    api.send(view["job"], "finish now")
    assert holder.wait(timeout=15) == 0
    output = json.loads(holder.stdout.read())
    assert output["decision"] == "block" and "steered: finish now" in output["reason"]
    assert hook(monkeypatch, capsys, "codex", "Stop", {"session_id": session}) is None  # Delivered once.


def test_codex_stop_yields_when_another_channel_delivers(agy):
    session = "019b0000-bbbb-2222-3333-444444444444"
    view = start("SLOW", parent=session)
    agy.settle(view["job"], "running")
    heard: list[str] = []
    listener = threading.Thread(target=lambda: heard.append(hostpush._listen(session, 30, yield_to_others=True)))
    listener.start()
    time.sleep(0.8)
    store._write_json(store.Job(view["job"]).dir / "delivered.json", {"seq": 99, "at": store.now()})
    listener.join(timeout=5)
    assert heard == [""] and api.status(view["job"])["status"] == "running"


# -- agy hooks -----------------------------------------------------------------------


def test_agy_hooks_bind_a_start_call_and_deliver_its_pushes(agy, monkeypatch, capsys):
    conversation = "aaaaaaaa-2222-3333-4444-555555555555"
    first = start("NOTIFY:found the bug", parent="mcp-5-abc", host="mcp")
    second = start("x", parent="mcp-5-abc", host="mcp", name="second")
    agy.settle(first["job"])
    agy.settle(second["job"])
    # Eager tools are called as mcp_<plugin>_<server>_<tool>, the others through call_mcp_tool.
    for call, result in (
        ({"name": "mcp_agy-subagent_agy_agy_start", "args": {"prompt": "x"}}, f"{first['job']}: running - memory none"),
        ({"name": "call_mcp_tool", "args": {"ServerName": "agy-subagent_agy", "ToolName": "agy_start",
                                            "Arguments": json.dumps({"prompt": "x", "name": "second"})}},
         "Tool call was moved to the background as task-2."),
    ):
        assert hook(monkeypatch, capsys, "agy", "PostToolUse", {"conversationId": conversation, "toolCall": call,
                                                                "result": result}) == {}
    codex_call = {"name": "mcp_codex-subagent_codex_codex_start", "args": {"prompt": "x"}}
    assert hook(monkeypatch, capsys, "agy", "PostToolUse", {"conversationId": "other", "toolCall": codex_call,
                                                            "result": first["job"]}) == {}
    assert api.status(first["job"])["parent"] == api.status(second["job"])["parent"] == conversation
    (step,) = hook(monkeypatch, capsys, "agy", "PreInvocation", {"conversationId": conversation})["injectSteps"]
    text = step["systemMessage"]["systemMessage"]
    assert text.startswith("Updates from agy subagents you started") and "reports a finding: found the bug" in text
    assert hook(monkeypatch, capsys, "agy", "PreInvocation", {"conversationId": conversation}) == {}


def test_agy_stop_holds_the_turn_only_for_a_subagent_no_call_waits_on(agy, monkeypatch, capsys):
    conversation = "bbbbbbbb-2222-3333-4444-555555555555"
    stops = iter(range(100))

    def stop() -> dict:  # agy numbers its Stops; every hook of one Stop gets the same payload
        return {"conversationId": conversation, "terminationReason": "NO_TOOL_CALL", "executionNum": next(stops)}

    assert hook(monkeypatch, capsys, "agy", "Stop", stop()) == {"decision": "stop"}  # No jobs.
    view = start("SLOW", parent=conversation)
    agy.settle(view["job"], "running")
    monkeypatch.setenv("AGY_SUBAGENT_LISTEN", "30")
    release = threading.Event()

    def background_call():
        with store.Job(view["job"]).listening():
            release.wait(20)

    listener = threading.Thread(target=background_call)
    listener.start()
    time.sleep(0.3)
    began = time.monotonic()
    assert hook(monkeypatch, capsys, "agy", "Stop", stop()) == {"decision": "stop"}  # The call brings the report.
    assert time.monotonic() - began < 3
    release.set()
    listener.join()
    monkeypatch.setenv("AGY_SUBAGENT_LISTEN", "20")
    sender = threading.Timer(1.0, lambda: api.send(view["job"], "finish now"))
    sender.start()
    output = hook(monkeypatch, capsys, "agy", "Stop", stop())  # Nothing listens now: the hook keeps the turn.
    sender.join()
    assert output["decision"] == "continue" and "steered: finish now" in output["reason"]
    cancelled = {"conversationId": conversation, "terminationReason": "USER_CANCELED"}
    assert hook(monkeypatch, capsys, "agy", "Stop", cancelled) == {"decision": "stop"}


# -- plugins ---------------------------------------------------------------------------


def test_plugin_manifests_are_consistent():
    claude = json.loads((PLUGIN / ".claude-plugin/plugin.json").read_text())
    codex = json.loads((PLUGIN / ".codex-plugin/plugin.json").read_text())
    market = json.loads((REPOSITORY / ".claude-plugin/marketplace.json").read_text())
    entry = {plugin["name"]: plugin for plugin in market["plugins"]}["agy-subagent"]
    assert claude["name"] == codex["name"] == entry["name"] == "agy-subagent"
    assert claude["version"] == codex["version"]
    assert (REPOSITORY / entry["source"]).resolve() == PLUGIN
    for key in ("hooks", "mcpServers", "skills"):
        assert (PLUGIN / codex[key]).exists(), key
    server = json.loads((PLUGIN / codex["mcpServers"]).read_text())["mcpServers"]["agy-subagent"]
    assert server["command"] == "agy-subagent" and server["args"] == ["mcp", "--host", "codex"]
    # Codex refuses unapproved MCP calls under approval_policy=never, and passes few variables.
    assert server["default_tools_approval_mode"] == "approve"
    assert {"MEM_PROFILE", "MEM_WORKSPACE", "MEM_MODE", "MEM_STATE_DIR", "MEM_FROZEN_MANIFEST",
            "AGY_SUBAGENT_STATE"} <= set(server["env_vars"])
    assert server["tool_timeout_sec"] > 3600  # agy_wait may block up to an hour.
    claude_hooks = json.loads((PLUGIN / "hooks/hooks.json").read_text())["hooks"]
    (stop,) = claude_hooks["Stop"][0]["hooks"]
    assert stop["asyncRewake"] is True and stop["timeout"] >= 86400
    codex_hooks = json.loads((PLUGIN / codex["hooks"]).read_text())["hooks"]
    assert set(codex_hooks) == set(claude_hooks) == {"PostToolUse", "UserPromptSubmit", "Stop"}
    assert all("asyncRewake" not in entry["hooks"][0] for entries in codex_hooks.values() for entry in entries)
    for name in ("skills/agy-subagent/SKILL.md", "codex-skills/agy-subagent/SKILL.md"):
        assert (PLUGIN / name).read_text().startswith("---\nname: agy-subagent\n")


def test_agy_plugin_is_consistent_with_the_others():
    manifest = json.loads((AGY_PLUGIN / "plugin.json").read_text())
    claude = json.loads((PLUGIN / ".claude-plugin/plugin.json").read_text())
    assert manifest["name"] == claude["name"] == "agy-subagent" and manifest["version"] == claude["version"]
    hooks = json.loads((AGY_PLUGIN / "hooks.json").read_text())["agy-subagent"]
    assert set(hooks) == {"PreInvocation", "PostToolUse", "Stop"}  # No PreToolUse: it could deny tools on failure.
    assert hooks["Stop"][0]["timeout"] >= 86400
    server = json.loads((AGY_PLUGIN / "mcp_config.json").read_text())["mcpServers"]["agy"]
    assert server["command"] == "agy-subagent" and server["args"] == ["mcp", "--listen", "--host", "agy"]
    # agy runs these calls in the background, so the report that ends one wakes the agent.
    assert {name: tool["background"] for name, tool in server["tools"].items()} == {
        "agy_start": "always", "agy_send": "always", "agy_wait": "always"}
    assert (AGY_PLUGIN / "skills/agy-subagent/SKILL.md").read_text().startswith("---\nname: agy-subagent\n")
    codex_agy = json.loads((REPOSITORY / "plugins/codex-subagent-agy/hooks.json").read_text())["codex-subagent"]
    assert json.dumps(codex_agy).replace("codex", "agy") == json.dumps(hooks).replace("codex", "agy")


@pytest.mark.parametrize("event,expected", [("PreInvocation", "{}\n"), ("Stop", '{"decision":"stop"}\n')])
def test_agy_plugin_shim_is_neutral_without_jobs_or_without_the_cli(agy, tmp_path, event, expected):
    def run(environment: dict) -> subprocess.CompletedProcess:
        return subprocess.run(["sh", str(AGY_PLUGIN / "hook.sh"), event], input='{"conversationId":"x"}',
                              env=environment, capture_output=True, text=True, timeout=30)

    done = run(dict(os.environ, AGY_SUBAGENT_STATE=str(tmp_path / "empty-state"), AGY_SUBAGENT_BIN=str(CLI)))
    assert (done.returncode, done.stdout) == (0, expected)
    start("x", parent="x")  # Jobs exist now, but the CLI cannot be found.
    done = run(dict(os.environ, AGY_SUBAGENT_BIN="/no/such/agy-subagent"))
    assert (done.returncode, done.stdout) == (0, expected)


def test_agy_plugin_shim_reaches_the_hook_through_the_cli(agy):
    view = start("ready", parent="conversation-9")
    agy.settle(view["job"])
    done = subprocess.run(["sh", str(AGY_PLUGIN / "hook.sh"), "PreInvocation"], input='{"conversationId":"conversation-9"}',
                          env=dict(os.environ, AGY_SUBAGENT_BIN=str(CLI)), capture_output=True, text=True, timeout=30)
    (step,) = json.loads(done.stdout)["injectSteps"]
    assert "echo: ready" in step["systemMessage"]["systemMessage"]


def codex_hook_command(event: str) -> str:
    codex = json.loads((PLUGIN / ".codex-plugin/plugin.json").read_text())
    hooks = json.loads((PLUGIN / codex["hooks"]).read_text())["hooks"]
    return hooks[event][0]["hooks"][0]["command"]


@pytest.mark.parametrize("host", ["claude", "codex"])
def test_plugin_shims_are_silent_without_jobs_or_without_the_cli(agy, tmp_path, host):
    def run(environment: dict, payload: str) -> subprocess.CompletedProcess:
        command = (["sh", str(PLUGIN / "hooks/hook.sh"), "claude", "Stop"] if host == "claude"
                   else ["sh", "-c", codex_hook_command("Stop")])
        return subprocess.run(command, input=payload, env=environment, capture_output=True, text=True, timeout=30)

    environment = dict(os.environ, AGY_SUBAGENT_STATE=str(tmp_path / "empty-state"), AGY_SUBAGENT_BIN=str(CLI))
    assert (run(environment, '{"session_id":"x"}').returncode, run(environment, "{}").stdout) == (0, "")
    start("x", parent="x")  # Jobs exist now, but the CLI cannot be found.
    environment = dict(os.environ, AGY_SUBAGENT_BIN="/no/such/agy-subagent")
    done = run(environment, '{"session_id":"x"}')
    assert (done.returncode, done.stdout) == (0, "")


def test_plugin_shims_reach_the_hook_through_the_cli(agy):
    view = start("ready", parent="session-9")
    agy.settle(view["job"])
    environment = dict(os.environ, AGY_SUBAGENT_BIN=str(CLI))
    done = subprocess.run(["sh", "-c", codex_hook_command("UserPromptSubmit")],
                          input=json.dumps({"session_id": "session-9"}), env=environment, capture_output=True, text=True)
    assert "echo: ready" in json.loads(done.stdout)["hookSpecificOutput"]["additionalContext"]


# -- MCP ----------------------------------------------------------------------------


class McpClient:
    def __init__(self, *options: str, **environment: str):
        self.process = subprocess.Popen([str(CLI), "mcp", *options], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                        text=True, env=dict(os.environ, **environment))
        self.next = 0

    def request(self, method: str, params: dict | None = None) -> dict:
        self.next += 1
        self.process.stdin.write(json.dumps({"jsonrpc": "2.0", "id": self.next, "method": method, "params": params or {}}) + "\n")
        self.process.stdin.flush()
        while True:
            message = json.loads(self.process.stdout.readline())
            if message.get("id") == self.next:
                return message

    def tool(self, tool_name: str, /, **arguments) -> tuple[str, bool]:
        result = self.request("tools/call", {"name": tool_name, "arguments": arguments})["result"]
        return result["content"][0]["text"], result["isError"]

    def close(self):
        self.process.stdin.close()
        self.process.wait(timeout=10)


def test_mcp_server_starts_waits_and_continues_a_job(agy):
    client = McpClient()
    try:
        hello = client.request("initialize", {"protocolVersion": "2025-06-18", "capabilities": {}})["result"]
        assert hello["serverInfo"]["name"] == "agy-subagent" and hello["protocolVersion"] == "2025-06-18"
        tools = {tool["name"]: tool for tool in client.request("tools/list")["result"]["tools"]}
        assert {"agy_start", "agy_wait", "agy_send", "agy_status", "agy_result", "agy_cancel", "agy_stop",
                "agy_answer", "agy_models", "agy_memory_profiles", "agy_events"} == set(tools)
        assert tools["agy_start"]["inputSchema"]["required"] == ["prompt", "memory", "name"]
        assert tools["agy_status"]["annotations"]["readOnlyHint"] is True
        assert tools["agy_start"]["annotations"]["readOnlyHint"] is False

        text, failed = client.tool("agy_start", prompt="NOTIFY:step one", memory="review", name="mcp-job",
                                   model="gemini-4-neon-low")
        assert not failed and "memory review" in text and "model gemini-4-neon (low)" in text
        job_id = text.split()[0].rstrip(":")
        assert store.Job(job_id).read()["parent"].startswith("mcp-")
        heard = ""
        deadline = time.monotonic() + 15
        while "finished turn 1" not in heard and time.monotonic() < deadline:
            heard += client.tool("agy_wait", timeout_seconds=5)[0]
        assert "reports a finding: step one" in heard and "echo: NOTIFY:step one" in heard
        assert "started a new turn" in client.tool("agy_send", job="mcp-job", prompt="again")[0]
        assert "echo: again" in client.tool("agy_wait", job=job_id, timeout_seconds=10)[0]
        assert client.tool("agy_result", job=job_id) == ("echo: again", False)
        assert job_id in client.tool("agy_status")[0]
        refused, failed = client.tool("agy_start", prompt="x", memory="missing", name="bad")
        assert failed and "Choose one of: inherit, none, default, review" in refused
        assert "missing argument" in client.tool("agy_send", job=job_id)[0]
        assert "- review: review title" in client.tool("agy_memory_profiles")[0]
        listing = client.tool("agy_models")[0]
        assert "gemini-4-neon (Gemini-4-Neon): effort low, medium, high, xhigh" in listing
        assert "gemini-pro-orchestrator (Orchestrator (Carbon)): no effort setting" in listing
        assert client.request("nope")["error"]["code"] == -32601
    finally:
        client.close()


def test_mcp_wait_answers_other_calls_meanwhile(agy):
    client = McpClient()
    try:
        client.request("initialize", {"protocolVersion": "2025-06-18"})
        text, _ = client.tool("agy_start", prompt="SLOW", memory="none", name="slow")
        job_id = text.split()[0].rstrip(":")
        client.next += 1
        waiting = client.next
        client.process.stdin.write(json.dumps({"jsonrpc": "2.0", "id": waiting, "method": "tools/call", "params": {
            "name": "agy_wait", "arguments": {"job": job_id, "timeout_seconds": 20}}}) + "\n")
        client.process.stdin.flush()
        time.sleep(0.5)
        client.next += 1
        client.process.stdin.write(json.dumps({"jsonrpc": "2.0", "id": client.next, "method": "tools/call", "params": {
            "name": "agy_send", "arguments": {"job": job_id, "prompt": "done"}}}) + "\n")
        client.process.stdin.flush()
        answers = {}
        while len(answers) < 2:
            message = json.loads(client.process.stdout.readline())
            answers[message["id"]] = message["result"]["content"][0]["text"]
        assert "added to the running turn" in answers[client.next]
        assert "steered: done" in answers[waiting]
    finally:
        client.close()


def strip_descriptions(value):
    if isinstance(value, dict):
        return {key: strip_descriptions(item) for key, item in value.items() if key != "description"}
    if isinstance(value, list):
        return [strip_descriptions(item) for item in value]
    return value


def test_mcp_for_agy_brings_back_the_report_and_says_when_to_use_invoke_subagent(agy):
    """agy runs start and send in the background (`--listen`): the call completes with the report."""
    client = McpClient("--listen", "--host", "agy")
    try:
        hello = client.request("initialize", {"protocolVersion": "2025-06-18", "capabilities": {}})["result"]
        listed = client.request("tools/list")["result"]["tools"]
        note = mcp.AgyMcp.HOST_NOTES["agy"]
        assert "invoke_subagent" in note and hello["instructions"] == mcp.LISTEN_INSTRUCTIONS + "\n\n" + note
        assert strip_descriptions(listed) == strip_descriptions(mcp.TOOLS)
        tools = {tool["name"]: tool for tool in listed}
        assert tools["agy_start"]["description"] == mcp.LISTEN_DESCRIPTIONS["agy_start"] + " " + note
        assert tools["agy_send"]["description"] == mcp.LISTEN_DESCRIPTIONS["agy_send"]
        assert tools["agy_start"]["description"].startswith("Start an Antigravity (agy) subagent")
        began = time.monotonic()
        text, failed = client.tool("agy_start", prompt="SLOW NOTIFY:which branch?", memory="none", name="asker",
                                   meta={"lane": "a"})
        assert not failed and time.monotonic() - began > 0.3
        assert "ag-" in text and '"asker"' in text and "which branch?" in text and "It is still working." in text
        job_id = text.split()[0].rstrip(":")
        record = store.Job(job_id).read()
        assert record["meta"] == {"lane": "a"} and record["parent"].startswith("mcp-")
        assert record["parent_provisional"] == "placeholder"  # Until the PostToolUse hook binds it.
        text, _ = client.tool("agy_send", job="asker", prompt="main")
        assert "added to the running turn" in text and "steered: main" in text and "still working" not in text
    finally:
        client.close()


def test_other_hosts_hear_nothing_about_invoke_subagent(agy):
    for options in ((), ("--host", "codex")):
        client = McpClient(*options)
        try:
            hello = client.request("initialize", {"protocolVersion": "2025-06-18", "capabilities": {}})["result"]
            listed = client.request("tools/list")["result"]["tools"]
        finally:
            client.close()
        assert hello["instructions"] == mcp.INSTRUCTIONS and listed == json.loads(json.dumps(mcp.TOOLS))


# -- CLI ----------------------------------------------------------------------------


def run_cli(*arguments: str, **environment: str) -> subprocess.CompletedProcess:
    return subprocess.run([str(CLI), *arguments], capture_output=True, text=True, timeout=60,
                          env=dict(os.environ, **environment), stdin=subprocess.DEVNULL)


def test_cli_detects_the_parent_and_waits_for_pushes(agy):
    started = run_cli("start", "--json", "--memory", "default", "--name", "cli", "NOTIFY:from cli",
                      CLAUDE_CODE_SESSION_ID="claude-session-7")
    view = json.loads(started.stdout)
    assert started.returncode == 0 and view["parent"] == "claude-session-7" and view["memory"] == "default"
    heard = ""
    for _ in range(4):
        waited = run_cli("wait", view["job"], "--timeout", "10")
        assert waited.returncode == 0
        heard += waited.stdout
        if "finished turn 1" in heard:
            break
    assert "reports a finding: from cli" in heard and "echo: NOTIFY:from cli" in heard
    assert run_cli("inbox", view["job"]).stdout.strip() == "No unread updates."
    assert run_cli("result", "cli", CLAUDE_CODE_SESSION_ID="claude-session-7").stdout.strip() == "echo: NOTIFY:from cli"
    assert view["job"] in run_cli("list", CLAUDE_CODE_SESSION_ID="claude-session-7").stdout
    assert run_cli("list", CLAUDE_CODE_SESSION_ID="someone-else").stdout.strip() == "No jobs."
    assert "- inherit: your own memory (you have none" in run_cli("memory-profiles").stdout


def test_cli_takes_the_prompt_after_options(agy):
    view = start("first", parent="p")
    agy.settle(view["job"])
    sent = run_cli("send", view["job"], "--effort", "low", "second", "--json")
    assert sent.returncode == 0, sent.stderr
    assert "echo: second" in run_cli("wait", view["job"], "--timeout", "15").stdout
    assert run_cli("send", view["job"], "a", "b").returncode == 2


def test_cli_wait_times_out_with_status_3_and_errors_with_1(agy):
    view = start("SLOW", parent="p")
    timed_out = run_cli("wait", view["job"], "--timeout", "0.5")
    assert timed_out.returncode == 3 and "No news yet; still working" in timed_out.stdout
    missing = run_cli("status", "ag-00000000")
    assert missing.returncode == 1 and "error: unknown job" in missing.stderr
    assert json.loads(run_cli("status", "--json", "ag-00000000").stdout) == {"error": "unknown job: ag-00000000"}
    no_memory = run_cli("start", "x")
    assert no_memory.returncode == 2 and "--memory" in no_memory.stderr
    piped = subprocess.run([str(CLI), "start", "--json", "--memory", "none", "--parent", "p", "-"], input="from stdin",
                           capture_output=True, text=True, timeout=60)
    job = json.loads(piped.stdout)["job"]
    assert "echo: from stdin" in run_cli("wait", job, "--timeout", "15").stdout
