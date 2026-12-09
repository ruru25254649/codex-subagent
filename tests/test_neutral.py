"""A reply that only starts, messages or answers subagents does not call the model again for their
receipts: the hooks end the turn, and a listener takes over (Claude Code)."""
from __future__ import annotations

import io
import json
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

from codex_subagent import api, hostpush, store
from subagent_core import hostpush as core, marks

REPOSITORY = Path(__file__).resolve().parents[1]
CLI = REPOSITORY / "bin" / "codex-subagent"
START = "mcp__plugin_subagents_codex-subagent__codex_start"
SEND = "mcp__plugin_subagents_agy-subagent__agy_send"


def reply(path: Path, message_id: str, calls: list[tuple[str, str]], *, text: str | None = None) -> None:
    """A reply as Claude Code writes it to the transcript: one entry per content block."""
    blocks = ([{"type": "text", "text": text}] if text else []) + [
        {"type": "tool_use", "id": call_id, "name": name, "input": {}} for call_id, name in calls]
    with open(path, "a") as handle:
        for block in blocks:
            entry = {"type": "assistant", "message": {"id": message_id, "role": "assistant",
                                                     "stop_reason": "tool_use", "content": [block]}}
            handle.write(json.dumps(entry) + "\n")


def post_tool_use(monkeypatch, capsys, session: str, transcript: Path, call_id: str, tool: str = START):
    payload = {"session_id": session, "transcript_path": str(transcript), "tool_use_id": call_id,
               "tool_name": tool, "tool_response": [{"type": "text", "text": "started"}]}
    monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps(payload)))
    assert hostpush.main("claude", "PostToolUse") == 0
    text = capsys.readouterr().out
    return json.loads(text) if text.strip() else None


@pytest.fixture
def busy(codex, monkeypatch, tmp_path):
    monkeypatch.setenv("CLAUDE_CODE_ENTRYPOINT", "cli")
    view = api.start("SLOW", memory_choice="none", parent="claude-1")
    codex.settle(view["job"], "running")
    return tmp_path / "transcript.jsonl"


def roots() -> list[Path]:
    return [store.Job.state_root()]


def test_the_transcript_names_every_call_of_the_reply(tmp_path):
    transcript = tmp_path / "t.jsonl"
    reply(transcript, "m1", [("a", START)])
    reply(transcript, "m2", [("b", START), ("c", "Bash")], text="Starting both.")
    assert core.reply_tool_calls(str(transcript), "c", wait=1) == [("b", START), ("c", "Bash")]
    assert core.reply_tool_calls(str(transcript), "a", wait=1) == [("a", START)]
    assert core.reply_tool_calls(str(transcript), "missing", wait=0.2) is None
    # Written a moment after the call ran: the hook waits for it.
    late = tmp_path / "late.jsonl"
    threading.Timer(0.5, lambda: reply(late, "m3", [("d", START)])).start()
    assert core.reply_tool_calls(str(late), "d", wait=3) == [("d", START)]


def test_a_reply_of_start_calls_alone_ends_the_turn(busy, monkeypatch, capsys):
    reply(busy, "m1", [("t1", START), ("t2", SEND)])
    marks.note_call(roots(), "t1", True)
    # The other call has not been answered yet: its own hook decides.
    assert post_tool_use(monkeypatch, capsys, "claude-1", busy, "t1") is None
    marks.note_call(roots(), "t2", True)
    output = post_tool_use(monkeypatch, capsys, "claude-1", busy, "t2", SEND)
    assert output == {"continue": False, "stopReason": core.STOP_REASON}
    assert marks.rested(roots(), "claude-1", "t2")


@pytest.mark.parametrize("case", ["other tool", "failed", "not interactive", "turned off"])
def test_anything_else_lets_the_model_go_on(busy, monkeypatch, capsys, case):
    calls = [("t1", START)] + ([("t2", "Bash")] if case == "other tool" else [])
    reply(busy, "m1", calls)
    marks.note_call(roots(), "t1", case != "failed")
    if case == "not interactive":
        monkeypatch.setenv("CLAUDE_CODE_ENTRYPOINT", "sdk-cli")  # claude -p: an ended turn ends the run
    if case == "turned off":
        monkeypatch.setenv("SUBAGENTS_NEUTRAL", "0")
    assert post_tool_use(monkeypatch, capsys, "claude-1", busy, "t1") is None
    assert not marks.rested(roots(), "claude-1", "t1")


def listener(session: str, call_id: str, **environment) -> subprocess.Popen:
    process = subprocess.Popen([str(CLI), "hook", "claude", "PostToolUseListener"], stdin=subprocess.PIPE,
                               stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                               env=dict(__import__("os").environ, CLAUDE_CODE_ENTRYPOINT="cli", **environment))
    process.stdin.write(json.dumps({"session_id": session, "tool_use_id": call_id, "tool_name": START}))
    process.stdin.close()
    return process


def test_the_background_hook_listens_once_the_turn_was_ended_for_it(busy, monkeypatch, capsys):
    (job,) = store.jobs_of("claude-1")
    waiting = listener("claude-1", "t1")
    left = listener("claude-1", "other-call", SUBAGENTS_REST_WAIT="2")  # Its call did not end the turn: the Stop hook will listen.
    reply(busy, "m1", [("t1", START)])
    marks.note_call(roots(), "t1", True)
    assert post_tool_use(monkeypatch, capsys, "claude-1", busy, "t1")["continue"] is False
    time.sleep(1.0)
    assert waiting.poll() is None
    api.send(job.id, "finish now")
    assert waiting.wait(timeout=20) == 2
    text = waiting.stderr.read()
    assert text.startswith("Updates from Codex subagents you started") and "steered: finish now" in text
    assert left.wait(timeout=20) == 0 and left.stderr.read() == ""


def test_it_can_be_forced_outside_an_interactive_session(busy, monkeypatch, capsys):
    monkeypatch.setenv("CLAUDE_CODE_ENTRYPOINT", "sdk-cli")
    monkeypatch.setenv("SUBAGENTS_NEUTRAL", "1")
    reply(busy, "m1", [("t1", START)])
    marks.note_call(roots(), "t1", True)
    assert post_tool_use(monkeypatch, capsys, "claude-1", busy, "t1")["continue"] is False
