"""agy parents are woken by doorbells: start, send and answer calls that agy runs in the background
and the server leaves open until the parent's subagents have news (`mcp --bells`)."""
from __future__ import annotations

import io
import itertools
import json
import os
import queue
import subprocess
import sys
import threading
import time
from pathlib import Path

from agy_subagent import api, hostpush, store
from subagent_core import bells

REPOSITORY = Path(__file__).resolve().parents[1]
CLI = REPOSITORY / "bin" / "agy-subagent"
STOPS = itertools.count()


class Client:
    """An MCP client whose calls can stay open: answers are collected as they come."""

    def __init__(self, *options: str, **environment: str):
        self.process = subprocess.Popen([str(CLI), "mcp", *options], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                        text=True, env=dict(os.environ, **environment))
        self.answers: queue.Queue = queue.Queue()
        self.ids = itertools.count(1)
        threading.Thread(target=self._read, daemon=True).start()
        self.send("initialize", {"protocolVersion": "2025-06-18"})
        self.answer(timeout=10)

    def _read(self) -> None:
        for line in self.process.stdout:
            self.answers.put(json.loads(line))

    def send(self, method: str, params: dict) -> int:
        request_id = next(self.ids)
        self.process.stdin.write(json.dumps({"jsonrpc": "2.0", "id": request_id, "method": method, "params": params}) + "\n")
        self.process.stdin.flush()
        return request_id

    def call(self, tool: str, /, **arguments) -> int:
        return self.send("tools/call", {"name": tool, "arguments": arguments})

    def answer(self, timeout: float) -> dict | None:
        try:
            return self.answers.get(timeout=timeout)
        except queue.Empty:
            return None

    def text(self, timeout: float) -> tuple[int, str, bool] | None:
        message = self.answer(timeout)
        if message is None:
            return None
        result = message["result"]
        return message["id"], result["content"][0]["text"] if result.get("content") else "", result.get("isError", False)

    def close(self) -> None:
        self.process.stdin.close()
        self.process.wait(timeout=10)


def roots() -> list[Path]:
    return [store.Job.state_root()]


def hook(monkeypatch, capsys, event: str, payload: dict):
    if event == "Stop":
        payload = {"executionNum": next(STOPS), "terminationReason": "NO_TOOL_CALL", **payload}
    monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps(payload)))
    assert hostpush.main("agy", event) == 0
    text = capsys.readouterr().out
    return json.loads(text) if text.strip() else None


def job_named(name: str) -> str:
    deadline = time.monotonic() + 15
    while time.monotonic() < deadline:
        for job in store.Job.all_jobs():
            if job.read().get("name") == name:
                return job.id
        time.sleep(0.05)
    raise AssertionError(f"no job named {name}")


def armed(parent: str, count: int, seconds: float = 15) -> None:
    deadline = time.monotonic() + seconds
    while len(bells.hanging(roots(), parent, armed=True)) != count:
        assert time.monotonic() < deadline, bells.hanging(roots(), parent)
        time.sleep(0.05)


def test_the_tools_say_that_they_stay_open(agy):
    client = Client("--host", "agy", "--bells")
    try:
        client.send("tools/list", {})
        tools = {tool["name"]: tool for tool in client.answer(10)["result"]["tools"]}
        assert "stays open until one of your subagents has news" in tools["agy_start"]["description"]
        assert "return immediately" not in tools["agy_start"]["description"]
        assert tools["agy_wait"]["annotations"]["readOnlyHint"] is True
        assert "stays open" in tools["agy_send"]["description"] and "stays open" in tools["agy_answer"]["description"]
        assert "stays open" not in tools["agy_status"]["description"]
    finally:
        client.close()
    client = Client("--host", "agy")  # Without --bells (plugins before 0.8): no doorbells.
    try:
        client.send("tools/list", {})
        assert "agy_wait" not in {tool["name"] for tool in client.answer(10)["result"]["tools"]}
    finally:
        client.close()


def test_doorbells_ring_one_at_a_time_while_others_work_and_all_at_the_end(agy, monkeypatch, capsys):
    parent = "dddddddd-1111-2222-3333-444444444444"
    client = Client("--host", "agy", "--bells", AGY_SUBAGENT_PARENT=parent)
    try:
        first = client.call("agy_start", prompt="SLOW", memory="none", name="first")
        armed(parent, 1)  # Calls run side by side: this one's doorbell is the older.
        second = client.call("agy_start", prompt="SLOW", memory="none", name="second")
        armed(parent, 2)
        a, b = job_named("first"), job_named("second")
        agy.settle(a, "running")
        agy.settle(b, "running")
        assert client.text(timeout=1.5) is None  # A start is not news.
        assert bells.capable(roots(), parent)

        api.send(a, "finish now")
        rung = client.text(timeout=15)
        assert rung[0] == first and rung[1] == bells.NEWS and not rung[2]  # The older one.
        assert client.text(timeout=1.0) is None  # The other stays, for the subagent still working.
        (step,) = hook(monkeypatch, capsys, "PreInvocation", {"conversationId": parent, "invocationNum": 0})["injectSteps"]
        text = step["systemMessage"]["systemMessage"]
        assert "steered: finish now" in text and f"- {b}" in text and "Nothing is listening" not in text
        hook(monkeypatch, capsys, "Stop", {"conversationId": parent})  # The parent's turn ends.

        api.send(b, "finish too")
        rung = client.text(timeout=15)
        assert rung[0] == second and rung[1] == bells.NEWS
        assert bells.hanging(roots(), parent) == []
    finally:
        client.close()


def test_doorbells_do_not_ring_while_the_parent_works(agy, monkeypatch, capsys):
    parent = "eeeeeeee-1111-2222-3333-444444444444"
    client = Client("--host", "agy", "--bells", AGY_SUBAGENT_PARENT=parent)
    try:
        client.call("agy_start", prompt="SLOW", memory="none", name="worker")
        client.call("agy_start", prompt="SLOW", memory="none", name="other")
        armed(parent, 2)
        job = job_named("worker")
        agy.settle(job, "running")
        hook(monkeypatch, capsys, "PreInvocation", {"conversationId": parent, "invocationNum": 0})  # Working.
        api.send(job, "finish now")
        assert client.text(timeout=2.0) is None  # Its next step brings the news.
        hook(monkeypatch, capsys, "Stop", {"conversationId": parent})  # It did not take another step.
        assert client.text(timeout=15)[1] == bells.NEWS
    finally:
        client.close()


def test_a_call_that_fails_answers_at_once_and_wait_needs_something_to_wait_for(agy):
    parent = "ffffffff-1111-2222-3333-444444444444"
    client = Client("--host", "agy", "--bells", AGY_SUBAGENT_PARENT=parent)
    try:
        client.call("agy_start", prompt="x", memory="missing", name="bad")
        _, text, failed = client.text(timeout=15)
        assert failed and "Choose one of" in text
        client.call("agy_wait")
        _, text, failed = client.text(timeout=15)
        assert not failed and text.startswith("Nothing to wait for")
        assert bells.hanging(roots(), parent) == []
    finally:
        client.close()


def test_left_over_doorbells_go_once_nothing_works(agy, monkeypatch, capsys):
    """The news went out with something the user said: the doorbells have nothing left to wait for."""
    parent = "abababab-1111-2222-3333-444444444444"
    client = Client("--host", "agy", "--bells", AGY_SUBAGENT_PARENT=parent)
    try:
        client.call("agy_start", prompt="SLOW", memory="none", name="only")
        armed(parent, 1)
        job = job_named("only")
        agy.settle(job, "running")
        hook(monkeypatch, capsys, "PreInvocation", {"conversationId": parent, "invocationNum": 0})  # The user spoke.
        api.send(job, "finish now")
        agy.settle(job)
        deadline = time.monotonic() + 10
        while not store.Job(job).has_news():
            assert time.monotonic() < deadline
            time.sleep(0.05)
        assert hook(monkeypatch, capsys, "PreInvocation", {"conversationId": parent, "invocationNum": 1})["injectSteps"]
        began = time.monotonic()
        _, text, _ = client.text(timeout=15)
        assert text == bells.DONE and time.monotonic() - began >= bells.LEFT_OVER - 0.5
    finally:
        client.close()


def test_stop_lets_the_turn_end_while_a_doorbell_is_open(agy, monkeypatch, capsys):
    parent = "cdcdcdcd-1111-2222-3333-444444444444"
    view = api.start("SLOW", memory_choice="none", parent=parent, linger=60)
    agy.settle(view["job"], "running")
    bell = bells.Bell.hang(store.Job.state_root(), parent)
    began = time.monotonic()
    assert hook(monkeypatch, capsys, "Stop", {"conversationId": parent}) == {"decision": "stop"}
    assert time.monotonic() - began < 2
    bell.take_down()
    # agy still runs background calls: a doorbell may be on its way.
    threading.Timer(0.5, lambda: bells.Bell.hang(store.Job.state_root(), parent)).start()
    assert hook(monkeypatch, capsys, "Stop", {"conversationId": parent, "fullyIdle": False}) == {"decision": "stop"}
    for leftover in bells.hanging(roots(), parent):
        leftover.take_down()

    # Nothing is listening: the agent is told to open a doorbell, once; then the turn is held.
    output = hook(monkeypatch, capsys, "Stop", {"conversationId": parent})
    assert output["decision"] == "continue" and "agy_wait" in output["reason"] and view["job"] in output["reason"]
    monkeypatch.setenv("AGY_SUBAGENT_LISTEN", "1")
    began = time.monotonic()
    assert hook(monkeypatch, capsys, "Stop", {"conversationId": parent, "continuationActive": True}) == {"decision": "stop"}
    assert time.monotonic() - began >= 0.9


def test_news_with_nothing_listening_says_how_to_listen(agy, monkeypatch, capsys):
    parent = "efefefef-1111-2222-3333-444444444444"
    working = api.start("SLOW", memory_choice="none", parent=parent, linger=60)
    done = api.start("NOTIFY:half way", memory_choice="none", parent=parent, linger=60)
    agy.settle(working["job"], "running")
    agy.settle(done["job"])
    bells.Bell.hang(store.Job.state_root(), parent).take_down()  # The host runs the servers with --bells.
    (step,) = hook(monkeypatch, capsys, "PreInvocation", {"conversationId": parent})["injectSteps"]
    text = step["systemMessage"]["systemMessage"]
    assert "reports a finding: half way" in text and "Nothing is listening" in text and "agy_wait" in text


def planner(path: Path, step: int, calls: list[dict]) -> None:
    with open(path, "a") as handle:
        handle.write(json.dumps({"step_index": step, "source": "MODEL", "type": "PLANNER_RESPONSE", "status": "DONE",
                                 **({"tool_calls": calls} if calls else {"content": "done"})}) + "\n")


def test_postinvocation_reads_the_steps_calls_from_the_transcript(agy, monkeypatch, capsys, tmp_path):
    parent = "12121212-1111-2222-3333-444444444444"
    view = api.start("SLOW", memory_choice="none", parent=parent, linger=60)
    agy.settle(view["job"], "running")
    transcript = tmp_path / "transcript.jsonl"

    def post(first: int) -> dict:
        return hook(monkeypatch, capsys, "PostInvocation", {"conversationId": parent, "initialNumSteps": first,
                                                             "transcriptPath": str(transcript)})

    planner(transcript, 1, [{"name": "mcp_agy_agy_start", "args": {"toolSummary": '"Start"'}},
                            {"name": "mcp_codex_codex_wait", "args": {}}])
    assert post(1) == {"terminationBehavior": "terminate"}
    planner(transcript, 5, [{"name": "call_mcp_tool", "args": {"ServerName": '"agy"', "ToolName": '"agy_send"'}}])
    assert post(4) == {"terminationBehavior": "terminate"}
    planner(transcript, 8, [{"name": "mcp_agy_agy_start", "args": {}}, {"name": "run_command", "args": {}}])
    assert post(8) == {}
    planner(transcript, 10, [])
    assert post(10) == {}
    # Written a moment after the hook began.
    threading.Timer(0.3, lambda: planner(transcript, 12, [{"name": "mcp_agy_agy_answer", "args": {}}])).start()
    assert post(12) == {"terminationBehavior": "terminate"}
