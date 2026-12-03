from __future__ import annotations

import io
import json
import os
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

from codex_subagent import api, hostpush, memory, store

REPOSITORY = Path(__file__).resolve().parents[1]
CLI = REPOSITORY / "bin" / "codex-subagent"


def hook(monkeypatch, capsys, host: str, event: str, payload: dict):
    monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps(payload)))
    assert hostpush.main(host, event) == 0
    text = capsys.readouterr().out
    return json.loads(text) if text.strip() else None


# -- Claude Code hooks -------------------------------------------------------------


def test_claude_hooks_deliver_each_push_once(codex, monkeypatch, capsys):
    view = api.start("NOTIFY:tests are green", parent="session-1", name="checker")
    codex.settle(view["job"])
    assert hook(monkeypatch, capsys, "claude", "PostToolUse", {"session_id": "another-session"}) is None
    assert hook(monkeypatch, capsys, "claude", "PostToolUse", {"session_id": "session-1", "agent_id": "sub"}) is None
    output = hook(monkeypatch, capsys, "claude", "PostToolUse", {"session_id": "session-1"})
    context = output["hookSpecificOutput"]
    assert context["hookEventName"] == "PostToolUse"
    text = context["additionalContext"]
    assert text.startswith("Updates from Codex subagents you started")
    assert f'Codex subagent {view["job"]} "checker" reports progress: tests are green' in text
    assert "finished turn 1 (completed" in text and "echo: NOTIFY:tests are green" in text
    assert hook(monkeypatch, capsys, "claude", "UserPromptSubmit", {"session_id": "session-1"}) is None
    assert hook(monkeypatch, capsys, "claude", "Stop", {"session_id": "session-1"}) is None


def stop_hook(session: str, **environment: str) -> subprocess.Popen:
    """The Claude Code Stop hook as the host runs it: a process, JSON on stdin, verdict in its exit status."""
    process = subprocess.Popen([str(CLI), "hook", "claude", "Stop"], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                               stderr=subprocess.PIPE, text=True, env=dict(os.environ, **environment))
    process.stdin.write(json.dumps({"session_id": session, "hook_event_name": "Stop"}))
    process.stdin.close()
    return process


def test_claude_stop_hook_delivers_an_unread_push_at_once(codex):
    view = api.start("done", parent="session-2")
    codex.settle(view["job"])
    hook_process = stop_hook("session-2")
    assert hook_process.wait(timeout=10) == 2
    assert "echo: done" in hook_process.stderr.read() and hook_process.stdout.read() == ""
    again = stop_hook("session-2")  # Nothing unread and nothing working: the agent may stop.
    assert again.wait(timeout=10) == 0 and again.stderr.read() == ""


def test_claude_stop_hook_stays_as_the_listener_and_wakes_the_agent(codex):
    view = api.start("SLOW NOTIFY:need a decision", parent="session-3", name="builder")
    assert api.wait(view["job"], timeout=10)["reason"] == "push"  # The agent has heard the first message.
    listener = stop_hook("session-3")
    time.sleep(1.2)
    assert listener.poll() is None  # The subagent is working and silent; the listener stays.
    second = stop_hook("session-3")  # The agent stopped again meanwhile: one listener is enough.
    assert second.wait(timeout=10) == 0 and second.stderr.read() == ""
    api.send(view["job"], "go ahead")  # The subagent finishes: its answer wakes the agent.
    assert listener.wait(timeout=15) == 2
    text = listener.stderr.read()
    assert text.startswith("Updates from Codex subagents you started") and "steered: go ahead" in text
    assert api.inbox("session-3")["pushes"] == []


def test_listener_leaves_without_taking_a_push_when_the_host_is_gone(codex):
    view = api.start("SLOW", parent="session-4")
    codex.settle(view["job"], "running")
    listener = stop_hook("session-4")
    time.sleep(0.8)
    listener.stderr.close()  # The host that would have been woken no longer reads.
    assert listener.wait(timeout=10) == 0
    api.send(view["job"], "finish")
    codex.settle(view["job"])
    assert [push["event"]["type"] for push in api.inbox("session-4")["pushes"]] == ["turn_completed"]


def test_hooks_never_break_the_host(codex, monkeypatch, capsys):
    monkeypatch.setattr(sys, "stdin", io.StringIO("not json"))
    assert hostpush.main("claude", "Stop") == 0 and capsys.readouterr().out == ""
    monkeypatch.setattr(sys, "stdin", io.StringIO("not json"))
    assert hostpush.main("agy", "Stop") == 0 and json.loads(capsys.readouterr().out) == {"decision": "stop"}
    monkeypatch.setattr(sys, "stdin", io.StringIO("[]"))
    assert hostpush.main("agy", "PreInvocation") == 0 and json.loads(capsys.readouterr().out) == {}


# -- Antigravity hooks ---------------------------------------------------------------


def test_agy_hook_adopts_mcp_started_jobs_and_injects_their_pushes(codex, monkeypatch, capsys):
    view = api.start("NOTIFY:found the bug", parent="mcp-77-abc", host="mcp")
    codex.settle(view["job"])
    conversation = "2797a912-0fb9-4dd7-8cdf-833a89e8e7a4"
    assert hook(monkeypatch, capsys, "agy", "PreInvocation", {"conversationId": conversation}) == {}
    for call in (
        {"name": "call_mcp_tool", "args": {"ServerName": "codex-subagent_codex", "ToolName": "codex_start"}},
        {"name": "mcp_codex-subagent_codex_codex_start", "args": {"prompt": "x"}},
    ):
        payload = {"conversationId": conversation, "toolCall": call, "result": f"{view['job']}: running - home default"}
        assert hook(monkeypatch, capsys, "agy", "PostToolUse", payload) == {}
    unrelated = {"conversationId": conversation, "toolCall": {"name": "run_command"}, "result": "cx-00000000"}
    assert hook(monkeypatch, capsys, "agy", "PostToolUse", unrelated) == {}
    assert api.status(view["job"])["parent"] == conversation
    output = hook(monkeypatch, capsys, "agy", "PreInvocation", {"conversationId": conversation})
    (step,) = output["injectSteps"]
    assert set(step["systemMessage"]) == {"systemMessage"}  # agy drops a step that carries metadata.
    assert "reports progress: found the bug" in step["systemMessage"]["systemMessage"]
    assert hook(monkeypatch, capsys, "agy", "PreInvocation", {"conversationId": conversation}) == {}


def test_agy_stop_listens_while_a_job_is_working(codex, monkeypatch, capsys):
    conversation = "11111111-2222-3333-4444-555555555555"
    view = api.start("SLOW", parent=conversation)
    codex.settle(view["job"], "running")
    monkeypatch.setenv("CODEX_SUBAGENT_LISTEN", "0.6")
    quiet = hook(monkeypatch, capsys, "agy", "Stop", {"conversationId": conversation, "terminationReason": "NO_TOOL_CALL"})
    assert quiet == {"decision": "stop"}  # Nothing was pushed in time; the agent may stop.
    monkeypatch.setenv("CODEX_SUBAGENT_LISTEN", "20")
    api.send(view["job"], "finish now")
    output = hook(monkeypatch, capsys, "agy", "Stop", {"conversationId": conversation, "terminationReason": "NO_TOOL_CALL"})
    assert output["decision"] == "continue" and "steered: finish now" in output["reason"]
    cancelled = {"conversationId": conversation, "terminationReason": "USER_CANCELED"}
    assert hook(monkeypatch, capsys, "agy", "Stop", cancelled) == {"decision": "stop"}


def test_agy_stop_hook_yields_when_another_channel_delivers(codex):
    conversation = "99999999-2222-3333-4444-555555555555"
    view = api.start("SLOW", parent=conversation)
    codex.settle(view["job"], "running")
    heard: list[str] = []
    listener = threading.Thread(target=lambda: heard.append(hostpush._listen(conversation, 30, yield_to_others=True)))
    listener.start()
    time.sleep(0.8)
    # A background codex_wait took a push: it wakes the agent, so the hook must let the turn end.
    store._write_json(store.Job(view["job"]).dir / "delivered.json", {"seq": 99, "at": store.now()})
    listener.join(timeout=5)
    assert heard == [""] and api.status(view["job"])["status"] == "running"


def test_claude_plugin_registers_the_stop_hook_as_a_background_waker():
    hooks = json.loads((REPOSITORY / "plugins/claude-code/hooks/hooks.json").read_text())["hooks"]
    (stop,) = hooks["Stop"][0]["hooks"]
    assert stop["asyncRewake"] is True and stop["timeout"] >= 86400
    assert all("asyncRewake" not in entry["hooks"][0] for event, entry in
               ((event, hooks[event][0]) for event in ("PostToolUse", "UserPromptSubmit")))


@pytest.mark.parametrize("plugin,event,expected", [
    ("plugins/agy/hook.sh", "PreInvocation", "{}\n"),
    ("plugins/agy/hook.sh", "Stop", '{"decision":"stop"}\n'),
    ("plugins/claude-code/hooks/hook.sh", "Stop", ""),
])
def test_plugin_shims_are_silent_without_jobs_or_without_the_cli(codex, tmp_path, plugin, event, expected):
    environment = dict(os.environ, CODEX_SUBAGENT_STATE=str(tmp_path / "empty-state"), CODEX_SUBAGENT_BIN=str(CLI))
    done = subprocess.run(["sh", str(REPOSITORY / plugin), event], input='{"conversationId":"x","session_id":"x"}',
                          env=environment, capture_output=True, text=True)
    assert (done.returncode, done.stdout) == (0, expected)
    api.start("x", parent="x")  # Jobs exist now, but the CLI cannot be found.
    environment = dict(os.environ, CODEX_SUBAGENT_BIN="/no/such/codex-subagent")
    done = subprocess.run(["sh", str(REPOSITORY / plugin), event], input="{}", env=environment, capture_output=True, text=True)
    assert (done.returncode, done.stdout) == (0, expected)


def test_plugin_shim_reaches_the_hook_through_the_cli(codex):
    view = api.start("ready", parent="session-9")
    codex.settle(view["job"])
    environment = dict(os.environ, CODEX_SUBAGENT_BIN=str(CLI))
    done = subprocess.run(["sh", str(REPOSITORY / "plugins/claude-code/hooks/hook.sh"), "PostToolUse"],
                          input=json.dumps({"session_id": "session-9"}), env=environment, capture_output=True, text=True)
    assert "echo: ready" in json.loads(done.stdout)["hookSpecificOutput"]["additionalContext"]


def test_plugin_manifests_are_consistent():
    agy = json.loads((REPOSITORY / "plugins/agy/plugin.json").read_text())
    claude = json.loads((REPOSITORY / "plugins/claude-code/.claude-plugin/plugin.json").read_text())
    assert agy["name"] == claude["name"] == "codex-subagent" and agy["version"] == claude["version"]
    hooks = json.loads((REPOSITORY / "plugins/agy/hooks.json").read_text())["codex-subagent"]
    assert set(hooks) == {"PreInvocation", "PostToolUse", "Stop"}  # No PreToolUse: it could deny tools on failure.
    server = json.loads((REPOSITORY / "plugins/agy/mcp_config.json").read_text())["mcpServers"]["codex"]
    assert server["tools"]["codex_wait"]["background"] == "always"


# -- MCP ----------------------------------------------------------------------------


class McpClient:
    def __init__(self, *options: str):
        self.process = subprocess.Popen([str(CLI), "mcp", *options], stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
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


def test_mcp_server_starts_waits_and_continues_a_job(codex):
    client = McpClient()
    try:
        hello = client.request("initialize", {"protocolVersion": "2025-06-18", "capabilities": {}})["result"]
        assert hello["serverInfo"]["name"] == "codex-subagent" and hello["protocolVersion"] == "2025-06-18"
        tools = {tool["name"]: tool for tool in client.request("tools/list")["result"]["tools"]}
        assert {"codex_start", "codex_wait", "codex_send", "codex_status", "codex_result", "codex_cancel"} <= set(tools)
        assert tools["codex_start"]["inputSchema"]["required"] == ["prompt", "name"]
        assert {"home", "model", "memory_task", "compact_limit"} <= set(tools["codex_start"]["inputSchema"]["properties"])

        text, failed = client.tool("codex_start", prompt="NOTIFY:step one", home="ABC", compact_limit="300k", name="mcp-job")
        assert not failed and "home codex-ABC" in text and "auto-compact at 300000 tokens" in text
        job_id = text.split()[0]
        assert store.Job(job_id).read()["parent"].startswith("mcp-")
        heard = ""
        deadline = time.monotonic() + 15
        while "finished turn 1" not in heard and time.monotonic() < deadline:
            heard += client.tool("codex_wait", timeout_seconds=5)[0]
        assert "reports progress: step one" in heard and "echo: NOTIFY:step one" in heard
        assert "started a new turn" in client.tool("codex_send", job="mcp-job", prompt="again")[0]
        assert "echo: again" in client.tool("codex_wait", job=job_id, timeout_seconds=10)[0]
        assert client.tool("codex_result", job=job_id) == ("echo: again", False)
        assert job_id in client.tool("codex_status")[0]
        assert client.tool("codex_start", prompt="x", home="missing")[1] is True
        assert "missing argument" in client.tool("codex_send", job=job_id)[0]
        assert client.request("nope")["error"]["code"] == -32601
    finally:
        client.close()


def test_mcp_listen_mode_makes_start_and_send_bring_back_the_report(codex):
    """For a host that runs tool calls in the background: the call that starts or messages a subagent
    completes when the subagent reports, which is what wakes the agent."""
    client = McpClient("--listen")
    try:
        client.request("initialize", {"protocolVersion": "2025-06-18", "capabilities": {}})
        began = time.monotonic()
        text, failed = client.tool("codex_start", prompt="SLOW NOTIFY:which branch?", name="asker")
        assert not failed and time.monotonic() - began > 0.3
        assert 'cx-' in text and '"asker"' in text and "which branch?" in text and "It is still working." in text
        job_id = text.split()[0]
        assert not store.Job(job_id).listener_attached()  # The call has returned; nothing listens now.
        text, _ = client.tool("codex_send", job="asker", prompt="main")
        assert "steered the running turn" in text and "steered: main" in text and "still working" not in text
        assert "idle" in text and api.status(job_id)["undelivered_pushes"] == 0
    finally:
        client.close()


def test_agy_hook_binds_a_backgrounded_start_by_its_name(codex, monkeypatch, capsys):
    conversation = "77777777-2222-3333-4444-555555555555"
    older = api.start("SLOW", parent="mcp-1-aaa", host="mcp", name="builder")
    time.sleep(1.1)
    newer = api.start("SLOW", parent="mcp-1-aaa", host="mcp", name="builder")
    other = api.start("SLOW", parent="mcp-1-aaa", host="mcp", name="tester")
    backgrounded = "Tool call was moved to the background as task-4."
    for call in (
        {"name": "mcp_codex-subagent_codex_codex_start", "args": {"prompt": "x", "name": "builder"}},
        {"name": "call_mcp_tool", "args": {"ServerName": "codex-subagent_codex", "ToolName": "codex_start",
                                           "Arguments": json.dumps({"prompt": "x", "name": "tester"})}},
    ):
        payload = {"conversationId": conversation, "toolCall": call, "result": backgrounded}
        assert hook(monkeypatch, capsys, "agy", "PostToolUse", payload) == {}
    assert api.status(newer["job"])["parent"] == conversation and api.status(other["job"])["parent"] == conversation
    assert api.status(older["job"])["parent"] == "mcp-1-aaa"
    monkeypatch.setenv("CODEX_SUBAGENT_ADOPT_WAIT", "0.3")
    unknown = {"conversationId": conversation, "result": backgrounded,
               "toolCall": {"name": "mcp_codex-subagent_codex_codex_start", "args": {"prompt": "x", "name": "nobody"}}}
    assert hook(monkeypatch, capsys, "agy", "PostToolUse", unknown) == {}


def test_agy_stop_does_not_hold_the_turn_while_a_call_is_listening(codex, monkeypatch, capsys):
    conversation = "88888888-2222-3333-4444-555555555555"
    view = api.start("SLOW", parent=conversation)
    codex.settle(view["job"], "running")
    monkeypatch.setenv("CODEX_SUBAGENT_LISTEN", "30")
    release = threading.Event()

    def background_call():
        with store.Job(view["job"]).listening():
            release.wait(20)

    listener = threading.Thread(target=background_call)
    listener.start()
    time.sleep(0.3)
    began = time.monotonic()
    stopped = hook(monkeypatch, capsys, "agy", "Stop", {"conversationId": conversation, "terminationReason": "NO_TOOL_CALL"})
    assert stopped == {"decision": "stop"} and time.monotonic() - began < 3
    release.set()
    listener.join()


# -- CLI ----------------------------------------------------------------------------


def run_cli(*arguments: str, **environment: str) -> subprocess.CompletedProcess:
    return subprocess.run([str(CLI), *arguments], capture_output=True, text=True, timeout=60,
                          env=dict(os.environ, **environment), stdin=subprocess.DEVNULL)


def test_cli_detects_the_parent_and_waits_for_pushes(codex):
    started = run_cli("start", "--json", "--home", "ABC", "--name", "cli", "NOTIFY:from cli",
                      CLAUDE_CODE_SESSION_ID="claude-session-7")
    view = json.loads(started.stdout)
    assert started.returncode == 0 and view["parent"] == "claude-session-7" and view["home"] == "codex-ABC"
    heard = ""
    for _ in range(4):
        waited = run_cli("wait", view["job"], "--timeout", "10")
        assert waited.returncode == 0
        heard += waited.stdout
        if "finished turn 1" in heard:
            break
    assert "reports progress: from cli" in heard and "echo: NOTIFY:from cli" in heard
    assert run_cli("inbox", view["job"]).stdout.strip() == "No unread updates."
    assert run_cli("result", view["job"]).stdout.strip() == "echo: NOTIFY:from cli"
    assert view["job"] in run_cli("list", CLAUDE_CODE_SESSION_ID="claude-session-7").stdout
    assert run_cli("list", CLAUDE_CODE_SESSION_ID="someone-else").stdout.strip() == "No jobs."
    assert "codex-ABC" in run_cli("homes").stdout


def test_cli_wait_times_out_with_status_3_and_errors_with_1(codex):
    view = api.start("SLOW", parent="p")
    timed_out = run_cli("wait", view["job"], "--timeout", "0.5")
    assert timed_out.returncode == 3 and "Timed out with jobs still working" in timed_out.stdout
    missing = run_cli("status", "cx-00000000")
    assert missing.returncode == 1 and "error: unknown job" in missing.stderr
    assert json.loads(run_cli("status", "--json", "cx-00000000").stdout) == {"error": "unknown job: cx-00000000"}
    piped = subprocess.run([str(CLI), "start", "--json", "--parent", "p", "-"], input="from stdin",
                           capture_output=True, text=True, timeout=60)
    job = json.loads(piped.stdout)["job"]
    assert "echo: from stdin" in run_cli("wait", job, "--timeout", "15").stdout


# -- memory-framework ----------------------------------------------------------------


def framework() -> Path | None:
    for candidate in (os.environ.get("CODEX_SUBAGENT_TEST_MEMORY_FRAMEWORK"), REPOSITORY.parent / "memory-framework"):
        if candidate and (Path(candidate) / "lib" / "memory_framework").is_dir():
            return Path(candidate)
    return None


_BANK = r'''
import sys
from pathlib import Path
framework, root = Path(sys.argv[1]), Path(sys.argv[2])
sys.path[:0] = [str(framework / "lib"), str(framework / "clients")]
from memory_framework.preflight import ensure_task_annotations
from memory_framework.workspace import Workspace
memory = root / ".memory"
(memory / "categories/reference").mkdir(parents=True)
(memory / "categories/reference/docs.md").write_text(
    '+++\nid = "reference.docs"\ntitle = "Docs"\nlayer = "reference"\n+++\n\n## Scope\n\nDocs.\n\n## Boundary\n\nNothing else.\n')
(memory / "records/reference/docs").mkdir(parents=True)
(memory / "records/reference/docs/port.md").write_text(
    '+++\nid = "reference.docs.port"\ntitle = "Port"\nlayer = "reference"\ncategory = "docs"\n'
    'load_when = "Read when work concerns the port."\n+++\n\n## Knowledge\n\nBANK_MARKER the port is 48213.\n')
def synth(value):
    if "enum" in value:
        return "not-always" if "not-always" in value["enum"] else "lazy"
    return {key: synth(item) for key, item in value.get("properties", {}).items()}
workspace = Workspace(root, framework_root=framework)
for task in ("all-lazy", "all-eager"):
    ensure_task_annotations(workspace, task, classify=lambda corpus, schema: (0, synth(schema)), client_name="test")
'''


@pytest.fixture
def bank(codex, tmp_path):
    root = framework()
    if root is None:
        pytest.skip("no memory-framework checkout next to this repository")
    workspace = tmp_path / "bank"
    workspace.mkdir()
    subprocess.run([sys.executable, str(root / "scripts" / "memory.py"), "--workspace", str(workspace), "init"],
                   check=True, capture_output=True)
    subprocess.run([sys.executable, "-c", _BANK, str(root), str(workspace)], check=True, capture_output=True)
    return root, workspace


def test_memory_task_becomes_developer_instructions_and_session_environment(codex, bank):
    root, workspace = bank
    listed = api.memory_tasks(memory_workspace=str(workspace), memory_framework=str(root))
    assert {"all-lazy", "all-eager"} <= {task["id"] for task in listed["tasks"]}
    view = api.start("x", memory_task="all-eager", memory_workspace=str(workspace), memory_mode="readonly",
                     memory_framework=str(root), home="ABC", parent="p")
    assert view["memory_task"] == "all-eager"
    codex.settle(view["job"])
    start = codex.requests("thread/start")[0]
    assert "BANK_MARKER the port is 48213." in start["params"]["developerInstructions"]
    assert start["params"]["developerInstructions"].rstrip().endswith("keep working.")
    assert start["memory_task"] == "all-eager"
    ready = [event for event in api.events(view["job"])["events"] if event["type"] == "memory_ready"][0]
    assert (ready["mode"], ready["loaded"], ready["lazy"]) == ("readonly", 1, 0)


def test_unknown_memory_task_fails_the_job_before_codex_starts(codex, bank):
    root, workspace = bank
    with pytest.raises(api.ApiError, match="unknown memory task 'nope'. Available: .*all-eager"):
        api.start("x", memory_task="nope", memory_workspace=str(workspace), memory_framework=str(root))
    assert not codex.requests("initialize")
    with pytest.raises(memory.MemorySetupError, match="is not a memory-framework checkout"):
        memory.framework_root(str(workspace))
