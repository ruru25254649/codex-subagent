"""What wakes a parent, and when: progress that only shows, updates that settle into one delivery,
both kinds of subagent delivered together, one hook per Stop, and a parent known from the start."""
from __future__ import annotations

import io
import json
import os
import subprocess
import sys
import threading
import time
from pathlib import Path

from agy_subagent import api as agy_api, hostpush as agy_hostpush
from codex_subagent import api, fmt, hostpush, mcp, store
from subagent_core import family as families, notify

REPOSITORY = Path(__file__).resolve().parents[1]
CLI = REPOSITORY / "bin" / "codex-subagent"


def hook(module, monkeypatch, capsys, host: str, event: str, payload: dict):
    monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps(payload)))
    assert module.main(host, event) == 0
    text = capsys.readouterr().out
    return json.loads(text) if text.strip() else None


def events_of(job_id: str, kind: str, seconds: float = 15) -> list[dict]:
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        found = [event for event in api.events(job_id)["events"] if event["type"] == kind]
        if found:
            return found
        time.sleep(0.05)
    raise AssertionError(f"no {kind} event in {job_id}")


# -- what the subagent sends -----------------------------------------------------------------


def test_progress_is_recorded_for_a_look_and_never_pushed(codex, tmp_path):
    view = api.start("SLOW NOTIFY:progress: parsed 3 of 7 modules", memory_choice="none", parent="p")
    (note,) = events_of(view["job"], "notify")
    assert note["kind"] == "progress" and note["push"] is False
    status = api.status(view["job"])
    assert status["undelivered_pushes"] == 0
    assert status["live"]["last_progress"] == "progress: parsed 3 of 7 modules"
    assert "  progress (" in fmt.job_text(status) and "parsed 3 of 7 modules" in fmt.job_text(status)
    replies = [json.loads(line)["tool_reply"] for line in (tmp_path / "codex-requests.jsonl").read_text().splitlines()
               if "tool_reply" in json.loads(line)]
    assert "does not interrupt the parent" in json.dumps(replies)
    api.send(view["job"], "finish")
    value = api.wait(view["job"], timeout=15)
    assert [push["event"]["type"] for push in value["pushes"]] == ["turn_completed"]


def test_progress_sent_too_often_draws_a_reminder(codex):
    view = api.start("x", memory_choice="none", parent="p")
    codex.settle(view["job"])
    job = store.Job(view["job"])
    replies = [notify.record(job, {"message": f"step {n}", "kind": "progress"}, 7)[0] for n in range(2)]
    assert "at most about every" not in replies[0] and "at most about every 10 minutes" in replies[1]
    reply, failed = notify.record(job, {"message": "the schema is wrong", "kind": "finding"}, 7)
    assert not failed and reply == "Delivered to the parent agent."
    pushed = [push["event"] for push in api.inbox(job_id=view["job"])["pushes"]]
    assert [(event["type"], event.get("kind")) for event in pushed] == [("turn_completed", None), ("notify", "finding")]
    assert notify.record(job, {"message": " ", "kind": "finding"}, 7)[1] is True
    assert notify.SCHEMA["required"] == ["message", "kind"]


# -- updates close together --------------------------------------------------------------------


def test_updates_that_come_close_together_wake_the_parent_once(codex, monkeypatch):
    monkeypatch.setenv("CODEX_SUBAGENT_SETTLE", "1.0")
    first = api.start("SLOW", memory_choice="none", parent="p", name="first")
    second = api.start("SLOW", memory_choice="none", parent="p", name="second")
    third = api.start("SLOW", memory_choice="none", parent="p", name="third")
    for view in (first, second, third):
        codex.settle(view["job"], "running")
    heard: list[dict] = []
    waiter = threading.Thread(target=lambda: heard.append(api.wait(parent="p", timeout=30)))
    waiter.start()
    api.send(first["job"], "done")
    time.sleep(0.4)
    api.send(second["job"], "done")  # Before the first update has settled: one delivery for both.
    waiter.join(timeout=30)
    (value,) = heard
    assert value["reason"] == "push"
    assert sorted(push["job"] for push in value["pushes"]) == sorted([first["job"], second["job"]])
    assert value["working"] == [third["job"]]


def test_a_question_is_not_held_back(codex, monkeypatch):
    monkeypatch.setenv("CODEX_SUBAGENT_SETTLE", "20")
    api.start("SLOW", memory_choice="none", parent="p")
    asking = api.start("SLOW NOTIFY:which branch?", memory_choice="none", parent="p")
    began = time.monotonic()
    value = api.wait(parent="p", timeout=30)
    assert time.monotonic() - began < 10
    assert [(push["job"], push["event"]["kind"]) for push in value["pushes"]] == [(asking["job"], "question")]


def test_updates_go_a_moment_after_the_last_subagent_stops_working():
    # A worker may say it is idle a moment before its report is written: wait for it.
    settle = families.Settle(quiet=10)
    assert not settle.ready(("a", 1), urgent_now=False, working=True)
    assert not settle.ready(("a", 1), urgent_now=False, working=False)
    time.sleep(families.STOPPED + 0.05)
    assert settle.ready(("a", 2), urgent_now=False, working=False)
    assert families.Settle(quiet=10).ready(("a", 1), urgent_now=True, working=True)  # A question goes at once.


# -- both kinds ----------------------------------------------------------------------------------


def test_a_codex_parent_hears_its_agy_subagent_while_a_codex_subagent_still_works(codex, agy, monkeypatch, capsys):
    session = "019b0000-cccc-2222-3333-444444444444"
    busy = api.start("SLOW", memory_choice="none", parent=session)
    helper = agy_api.start("SLOW", memory_choice="none", parent=session, linger=60)
    codex.settle(busy["job"], "running")
    agy.settle(helper["job"], "running")
    monkeypatch.setenv("CODEX_SUBAGENT_LISTEN", "30")
    threading.Timer(1.0, lambda: agy_api.send(helper["job"], "finish now")).start()
    began = time.monotonic()
    # The Codex plugin's Stop hook holds the turn; the agy subagent's answer ends the hold.
    output = hook(hostpush, monkeypatch, capsys, "codex", "Stop", {"session_id": session, "turn_id": "t1"})
    assert time.monotonic() - began < 15
    assert output["decision"] == "block"
    assert "Updates from agy subagents you started" in output["reason"] and "steered: finish now" in output["reason"]
    assert f"Still working:\n- {busy['job']}" in output["reason"]
    assert api.status(busy["job"])["status"] == "running"


def test_a_wait_brings_the_other_kinds_updates_too(codex, agy):
    session = "019b0000-dddd-2222-3333-444444444444"
    api.start("SLOW", memory_choice="none", parent=session)
    helper = agy_api.start("NOTIFY:the API is down", memory_choice="none", parent=session, linger=60)
    value = api.wait(parent=session, timeout=20)
    assert value["reason"] == "push" and value["pushes"] == []  # Nothing of its own kind...
    assert f"agy subagent {helper['job']} reports a finding: the API is down" in value["text"]  # ...but the other's.
    pushed = json.loads(json.dumps(value))["other_kinds"]["agy-subagent"]  # As `wait --json` prints it.
    assert pushed[0]["job"] == helper["job"] and pushed[0]["event"]["kind"] == "finding"


def test_hooks_of_one_stop_answer_it_once(codex, agy, monkeypatch, capsys):
    session = "019b0000-eeee-2222-3333-444444444444"
    view = api.start("SLOW", memory_choice="none", parent=session)
    codex.settle(view["job"], "running")
    monkeypatch.setenv("CODEX_SUBAGENT_LISTEN", "1.0")
    monkeypatch.setenv("AGY_SUBAGENT_LISTEN", "1.0")
    stop = {"session_id": session, "turn_id": "t7", "last_assistant_message": "done for now"}
    began = time.monotonic()
    assert hook(hostpush, monkeypatch, capsys, "codex", "Stop", stop) is None  # Held, nothing came.
    assert time.monotonic() - began >= 0.9
    began = time.monotonic()
    # A host that runs its Stop hooks one after another gives the next one the same payload.
    assert hook(agy_hostpush, monkeypatch, capsys, "codex", "Stop", stop) is None
    assert time.monotonic() - began < 0.5
    began = time.monotonic()
    assert hook(agy_hostpush, monkeypatch, capsys, "codex", "Stop", dict(stop, turn_id="t8")) is None
    assert time.monotonic() - began >= 0.9  # The next Stop is held again.


def test_claude_stops_with_the_same_payload_are_each_listened_to(codex, monkeypatch, capsys):
    # Claude Code runs a Stop's hooks in parallel, and its Stop payload need not change from one
    # turn to the next: a Stop soon after the last is still a new one.
    session = "claude-session-9"
    view = api.start("SLOW", memory_choice="none", parent=session)
    codex.settle(view["job"], "running")
    monkeypatch.setenv("CODEX_SUBAGENT_LISTEN", "0.8")
    stop = {"session_id": session, "transcript_path": "/t.jsonl", "stop_hook_active": False}
    for _ in range(2):
        began = time.monotonic()
        assert hook(hostpush, monkeypatch, capsys, "claude", "Stop", stop) is None
        assert time.monotonic() - began >= 0.7


def test_hooks_of_one_stop_run_side_by_side_hold_once(codex, agy, monkeypatch):
    session = "019b0000-ffff-2222-3333-444444444444"
    view = api.start("SLOW", memory_choice="none", parent=session)
    codex.settle(view["job"], "running")
    stop = json.dumps({"session_id": session, "turn_id": "t1"})
    environment = dict(os.environ, CODEX_SUBAGENT_LISTEN="3", AGY_SUBAGENT_LISTEN="3")
    began = time.monotonic()
    first = subprocess.Popen([str(CLI), "hook", "codex", "Stop"], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                             text=True, env=environment)
    first.stdin.write(stop)
    first.stdin.close()
    time.sleep(0.5)
    second = subprocess.run([str(REPOSITORY / "bin" / "agy-subagent"), "hook", "codex", "Stop"], input=stop,
                            capture_output=True, text=True, env=environment, timeout=30)
    assert second.returncode == 0 and second.stdout == "" and time.monotonic() - began < 2.5
    assert first.wait(timeout=30) == 0 and time.monotonic() - began >= 2.5


# -- the MCP server ----------------------------------------------------------------------------


class McpClient:
    def __init__(self, *options: str):
        self.process = subprocess.Popen([str(CLI), "mcp", *options], stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
        self.next = 0

    def send(self, method: str, params: dict | None = None) -> int:
        self.next += 1
        self.process.stdin.write(json.dumps({"jsonrpc": "2.0", "id": self.next, "method": method, "params": params or {}}) + "\n")
        self.process.stdin.flush()
        return self.next

    def read(self) -> dict:
        return json.loads(self.process.stdout.readline())

    def request(self, method: str, params: dict | None = None) -> dict:
        number = self.send(method, params)
        while True:
            message = self.read()
            if message.get("id") == number:
                return message

    def close(self):
        self.process.stdin.close()
        self.process.wait(timeout=10)


def test_an_agy_caller_is_the_jobs_parent_from_the_start(codex):
    client = McpClient("--host", "agy")
    conversation, root = "2122e4e9-006e-4f9a-98af-6a2efef6ebb7", "99999999-006e-4f9a-98af-6a2efef6ebb7"
    try:
        client.request("initialize", {"protocolVersion": "2025-06-18"})
        result = client.request("tools/call", {"name": "codex_start", "arguments": {
            "prompt": "SLOW", "memory": "none", "name": "early"}, "_meta": {
            "antigravity.google/conversation_id": conversation, "antigravity.google/root_conversation_id": root,
            "progressToken": "x:1"}})["result"]
    finally:
        client.close()
    job_id = result["content"][0]["text"].split()[0].rstrip(":")
    record = store.Job(job_id).read()
    assert record["parent"] == conversation and "parent_provisional" not in record
    assert [job.id for job in store.jobs_of(conversation)] == [job_id]  # Its updates are delivered from the start.


def test_a_wake_brings_the_new_progress_of_those_still_working(codex, monkeypatch, capsys):
    session = "019b0000-9999-2222-3333-444444444444"
    busy = api.start("SLOW NOTIFY:progress: half of the files read", memory_choice="none", parent=session, name="reader")
    done = api.start("SLOW", memory_choice="none", parent=session)
    events_of(busy["job"], "notify")
    codex.settle(done["job"], "running")
    monkeypatch.setenv("CODEX_SUBAGENT_LISTEN", "20")
    threading.Timer(0.5, lambda: api.send(done["job"], "finish")).start()
    output = hook(hostpush, monkeypatch, capsys, "codex", "Stop", {"session_id": session, "turn_id": "a"})
    assert f'Still working:\n- {busy["job"]} "reader" (progress ' in output["reason"]
    assert output["reason"].rstrip().endswith("progress: half of the files read")
    # Progress alone never wakes the parent, and what it has seen comes no more.
    api.send(done["job"], "again")
    output = hook(hostpush, monkeypatch, capsys, "codex", "Stop", {"session_id": session, "turn_id": "b"})
    assert output["reason"].rstrip().endswith(f'- {busy["job"]} "reader"')


def test_the_server_has_no_wait_and_tells_the_agent_to_end_its_turn():
    tools = {tool["name"] for tool in mcp.TOOLS}
    assert "codex_wait" not in tools and {"codex_start", "codex_send", "codex_status", "codex_answer"} <= tools
    assert "end your turn" in mcp.INSTRUCTIONS and "nothing to poll" in mcp.INSTRUCTIONS
